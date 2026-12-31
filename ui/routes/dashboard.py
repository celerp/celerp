# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from ui.api_client import APIError
import asyncio

from ui.assets import static_url
from ui.components.demo_items import DEMO_ITEMS_FILTER, DEMO_ITEMS_URL
from ui.components.icons import icon, import_icon
from ui.components.import_access import can_import_documents
from ui.components.module_off import can_open
from ui.components.shell import base_shell, load_error, page_header, star_supporter_card, page_title
from ui.components.start_options import start_options, supported_sources
from ui.config import get_token as _token, get_role as _get_role
from ui.components.table import fmt_money as _fmt_money
from ui.i18n import t, get_lang
from ui.routes.reports import EXPIRING_PATH
from ui.components.funds import fund_waiting_banner
from ui.components.tax_upgrade import tax_upgrade_links
from celerp.services.permissions import role_has_permission as _role_has_permission
from ui.routes.company_backup import SETTINGS as _RESTORE
from ui.routes.migrations import COMPANY as _MIGRATE
from ui.routes.setup import setup_finished
from urllib.parse import urlencode as _urlencode
from ui.components.encode import js_value, raw_html, safe_url
from decimal import Decimal
from celerp.services.money import to_decimal, to_float

# The invoice lists the receivables cards open: what is overdue, and what still awaits payment.
_AR_OVERDUE_HREF = "/docs?type=invoice&overdue_only=1"
_AR_OUTSTANDING_HREF = "/docs?type=invoice&awaiting_only=1"
_EXPIRING_LINK = (EXPIRING_PATH, "Expiring Soon", "Items expiring soon")
_SALES_LINK = ("/docs?type=invoice", "Sales", "Sales invoices")


# ---------------------------------------------------------------------------
# Render-time label resolution
# ---------------------------------------------------------------------------
# The vertical configs below hold English KPI-card labels and quick-link
# label/description text as data. Each distinct string maps to a translation
# KEY here; the display value is resolved with t(key) at render time (never at
# import time, which would freeze the language). Keys reuse an existing catalog
# entry where the English already has one; genuinely new strings live under
# dashboard.*.
_DASH_LABEL_KEYS: dict[str, str] = {
    "Memo Out": "enum.item_status.memo_out",
    "Stock Value": "dashboard.stock_value",
    "Cost Basis": "dashboard.cost_basis",
    "AR Outstanding": "dashboard.ar_outstanding",
    "AR Overdue": "dashboard.ar_overdue",
    "Purchase Orders Pending": "dashboard.pos_pending",
    "Deal Pipeline": "dashboard.deal_pipeline",
    "Items Reserved": "dashboard.items_reserved",
    "Revenue MTD": "dashboard.revenue_mtd",
    "Stock Value (Cost)": "dashboard.stock_value_cost",
    "Stock Value (Retail)": "dashboard.stock_value_retail",
    "Pipeline": "dashboard.pipeline",
    "Works Available": "dashboard.works_available",
    "On Approval": "dashboard.on_approval",
    "Acquisitions": "dashboard.acquisitions",
    "Expiring Soon": "dashboard.expiring_soon",
    "Low / Out of Stock": "dashboard.low_out_of_stock",
    "Inventory Value": "dashboard.inventory_value",
    "Active Stock": "dashboard.active_stock",
    "Cost Value": "dashboard.cost_value",
    "Low Stock": "dashboard.low_stock",
    "Active Deals": "dashboard.active_deals",
    "Pipeline Value": "dashboard.pipeline_value",
    "Retainer / Recurring": "dashboard.retainer_recurring",
    "AP Outstanding": "dashboard.ap_outstanding",
    "Clients": "dashboard.clients",
    "Deals Won MTD": "dashboard.deals_won_mtd",
    "Active Subscriptions": "dashboard.active_subscriptions",
    "Billing Issues": "dashboard.billing_issues",
    "New Customers MTD": "dashboard.new_customers_mtd",
    "Active Tenancies": "dashboard.active_tenancies",
    "Rent Collected MTD": "dashboard.rent_collected_mtd",
    "Overdue Rent": "dashboard.overdue_rent",
    "Total Receivable": "dashboard.total_receivable",
    "Maintenance Spend": "dashboard.maintenance_spend",
    "Prospects": "dashboard.prospects",
    "Revenue YTD": "dashboard.revenue_ytd",
    "Consignment": "dashboard.consignment",
    "Orders Pending": "dashboard.orders_pending",
    "Inventory (active)": "dashboard.inventory_active",
    "Retail Value": "dashboard.retail_value",
    "Stock": "activity.stock",
    "Invoices": "nav.invoices",
    "Purchase Orders": "nav.purchase_orders",
    "Contacts": "dashboard.contacts",
    "AR Aging": "page.ar_aging",
    "Sales": "dashboard.sales",
    "Purchases": "dashboard.purchases",
    "Client Pipeline": "dashboard.client_pipeline",
    "Sourcing": "dashboard.sourcing",
    "Works": "dashboard.works",
    "Collectors": "dashboard.collectors",
    "Reports": "nav.reports",
    "Wholesale Accounts": "dashboard.wholesale_accounts",
    "Accounts": "dashboard.accounts",
    "Overdue": "status.overdue",
    "Retainers": "dashboard.retainers",
    "Vendor Bills": "nav.vendor_bills",
    "Subscriptions": "nav.subscriptions",
    "Tenancies": "dashboard.tenancies",
    "Maintenance": "dashboard.maintenance",
    "Rent Aging": "dashboard.rent_aging",
    "Expiring": "dashboard.expiring",
    "Buyers": "dashboard.buyers",
    "Sales Pipeline": "dashboard.sales_pipeline",
    "Low Stock / Reorder": "dashboard.low_stock_reorder",
    "Orders / Returns": "dashboard.orders_returns",
    "Inventory": "nav.inventory",
    "Customers": "nav.customers",
    "All inventory": "dashboard.all_inventory",
    "Items on consignment": "dashboard.items_on_consignment",
    "Sales invoices": "dashboard.sales_invoices",
    "Supplier orders": "dashboard.supplier_orders",
    "CRM": "nav.crm",
    "Outstanding receivables": "dashboard.outstanding_receivables",
    "All stock": "dashboard.all_stock",
    "On consignment": "dashboard.on_consignment",
    "All pieces": "dashboard.all_pieces",
    "Pieces on memo": "dashboard.pieces_on_memo",
    "CRM deals": "dashboard.crm_deals",
    "Purchase orders": "dashboard.purchase_orders",
    "All works": "dashboard.all_works",
    "Works on approval": "dashboard.works_on_approval",
    "Items expiring soon": "dashboard.items_expiring_soon",
    "At or below reorder": "dashboard.at_or_below_reorder",
    "Analytics": "dashboard.analytics",
    "B2B CRM": "dashboard.b2b_crm",
    "All invoices": "dashboard.all_invoices",
    "Past due invoices": "dashboard.past_due_invoices",
    "Recurring subscriptions": "dashboard.recurring_subscriptions",
    "AP": "dashboard.ap",
    "Receivables aging": "dashboard.receivables_aging",
    "All subscriptions": "dashboard.all_subscriptions",
    "Billing": "dashboard.billing",
    "Receivables": "dashboard.receivables",
    "Failed payments": "dashboard.failed_payments",
    "Active leases": "dashboard.active_leases",
    "Rent invoices": "dashboard.rent_invoices",
    "Past due rent": "dashboard.past_due_rent",
    "Repair/maintenance orders": "dashboard.repair_maintenance_orders",
    "All titles": "dashboard.all_titles",
    "Publisher consignment": "dashboard.publisher_consignment",
    "All parts/vehicles": "dashboard.all_parts_vehicles",
    "View and manage stock": "dashboard.view_and_manage_stock",
    "CRM contacts": "dashboard.crm_contacts",
    "Accounting": "page.accounting",
    "Journal": "acct.tab_journal",
}


def _dl(text: str) -> str:
    """Translate a config-supplied label/description at render time via its
    catalog key. Falls back to the raw English if no key is mapped (degrade
    honestly) so an unmapped string is still shown rather than dropped."""
    key = _DASH_LABEL_KEYS.get(text)
    return t(key) if key else text


# ---------------------------------------------------------------------------
# Vertical configuration
# ---------------------------------------------------------------------------
# Each entry defines what a business in that vertical cares about.
# Keys:
#   kpis:         list of KPI card specs (order = display order)
#   quick_links:  list of (href, label, description) tuples
#   charts:       list of chart ids to show ("ar_aging", "inventory_cat")
#   show_activity: bool
#
# KPI spec keys:
#   key:      unique id (used for CSS / data extraction)
#   label:    card header
#   value_fn: name of a function in _KPI_VALUES that computes the value string
#   sub_fn:   name of a function for the sub-label (optional)
#   href:     where the card links (optional)
#   alert_fn: name of a function returning bool - if True, card gets alert styling
# ---------------------------------------------------------------------------

_VERTICAL_CONFIGS: dict[str, dict] = {
    "gemstones": {
        "kpis": [
            {"key": "memo_out",       "label": "Memo Out",         "value_fn": "memo_balance",      "sub_fn": "memo_count_sub",        "href": "/inventory?status=memo_out",                        "alert_fn": "memo_exposure_high"},
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "retail_total",      "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "cost_basis",     "label": "Cost Basis",       "value_fn": "cost_total",        "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "view_inventory_costs"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub", "href": _AR_OUTSTANDING_HREF,         "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [
            {"key": "pipeline",       "label": "Deal Pipeline",    "value_fn": "deal_value_pipeline","sub_fn": "active_deals_sub",     "href": "/crm"},
            {"key": "reserved",       "label": "Items Reserved",   "value_fn": "items_reserved",    "sub_fn": None,                    "href": "/inventory?filter=reserved"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": None,                    "href": "/reports"},
        ],
        "quick_links": [
            ("/inventory",              "Stock",          "All inventory"),
            ("/inventory?status=memo_out","Memo Out",       "Items on consignment"),
            ("/docs?type=invoice",       "Invoices",       "Sales invoices"),
            ("/docs?type=purchase_order","Purchase Orders","Supplier orders"),
            ("/crm",                     "Contacts",       "CRM"),
            ("/reports/ar-aging",        "AR Aging",       "Outstanding receivables"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "coins_precious_metals": {
        "kpis": [
            {"key": "stock_cost",     "label": "Stock Value (Cost)","value_fn": "cost_total",       "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "stock_retail",   "label": "Stock Value (Retail)","value_fn": "retail_total",  "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "edit_inventory"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",   "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "memo_out",       "label": "Memo Out",         "value_fn": "memo_balance",     "sub_fn": "memo_count_sub",        "href": "/inventory?status=memo_out"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count","sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",      "sub_fn": None,                    "href": "/reports"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",               "Stock",           "All stock"),
            _SALES_LINK,
            ("/docs?type=purchase_order", "Purchases",       "Supplier orders"),
            ("/crm",                      "Contacts",        "CRM"),
            ("/reports/ar-aging",         "AR Aging",        "Outstanding receivables"),
            ("/inventory?status=memo_out", "Memo Out",        "On consignment"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "watches": {
        "kpis": [
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "retail_total",      "sub_fn": "active_pieces_sub",     "href": "/inventory"},
            {"key": "cost_basis",     "label": "Cost Basis",       "value_fn": "cost_total",        "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "view_inventory_costs"},
            {"key": "memo_out",       "label": "Memo Out",         "value_fn": "memo_balance",      "sub_fn": "memo_count_sub",        "href": "/inventory?status=memo_out",                        "alert_fn": "memo_positive"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "pipeline",       "label": "Pipeline",         "value_fn": "deal_value_pipeline","sub_fn": "active_deals_sub",     "href": "/crm"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",               "Stock",           "All pieces"),
            ("/inventory?status=memo_out", "Memo Out",        "Pieces on memo"),
            ("/crm",                      "Client Pipeline", "CRM deals"),
            ("/docs?type=invoice",        "Sales",           "Invoices"),
            ("/docs?type=purchase_order", "Sourcing",        "Purchase orders"),
            ("/reports/ar-aging",         "AR Aging",        "Outstanding receivables"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "artwork": {
        "kpis": [
            {"key": "works_avail",    "label": "Works Available",  "value_fn": "active_items_count","sub_fn": "retail_total_sub",      "href": "/inventory"},
            {"key": "memo_out",       "label": "On Approval",      "value_fn": "memo_balance",      "sub_fn": "memo_count_sub",        "href": "/inventory?status=memo_out",                        "alert_fn": "memo_positive"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": "gross_sales_sub",       "href": "/reports"},
            {"key": "pipeline",       "label": "Pipeline",         "value_fn": "deal_value_pipeline","sub_fn": "active_deals_sub",     "href": "/crm"},
            {"key": "pos_pending",    "label": "Acquisitions",     "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",               "Works",           "All works"),
            ("/inventory?status=memo_out", "On Approval",     "Works on approval"),
            ("/crm",                      "Collectors",      "CRM"),
            ("/docs?type=invoice",        "Sales",           "Invoices"),
            ("/reports/ar-aging",         "AR Aging",        "Outstanding receivables"),
            ("/docs?type=purchase_order", "Acquisitions",    "Purchases"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "food_beverage": {
        "kpis": [
            {"key": "expiring",       "label": "Expiring Soon",    "value_fn": "items_expiring_30d","sub_fn": "within_30d_sub",        "href": EXPIRING_PATH,                  "alert_fn": "expiring_positive"},
            {"key": "low_stock",      "label": "Low / Out of Stock","value_fn": "low_stock_items",  "sub_fn": "items_at_zero_sub",     "href": "/inventory?filter=low_stock",                      "alert_fn": "low_stock_positive"},
            {"key": "inv_value",      "label": "Inventory Value",  "value_fn": "cost_total",        "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": None,                    "href": "/reports"},
            {"key": "revenue_ytd",    "label": "Revenue YTD",      "value_fn": "revenue_ytd",       "sub_fn": None,                    "href": "/reports"},
            {"key": "retail_value",   "label": "Stock Value (Retail)", "value_fn": "retail_total",  "sub_fn": None,                    "href": "/inventory"},
        ],
        "quick_links": [
            ("/inventory",                "Stock",           "All inventory"),
            _EXPIRING_LINK,
            ("/inventory?filter=low_stock", "Low Stock",      "At or below reorder"),
            _SALES_LINK,
            ("/docs?type=purchase_order",  "Purchase Orders", "Supplier orders"),
            ("/reports",                   "Reports",         "Analytics"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "fashion": {
        "kpis": [
            {"key": "active_stock",   "label": "Active Stock",     "value_fn": "active_items_count","sub_fn": "retail_total_sub",      "href": "/inventory"},
            {"key": "cost_basis",     "label": "Cost Value",       "value_fn": "cost_total",        "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "view_inventory_costs"},
            {"key": "low_stock",      "label": "Low Stock",        "value_fn": "low_stock_items",   "sub_fn": "items_at_zero_sub",     "href": "/inventory?filter=low_stock",                      "alert_fn": "low_stock_positive"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": "ytd_sub",               "href": "/reports"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",                "Stock",           "All inventory"),
            ("/inventory?filter=low_stock","Low Stock",       "At or below reorder"),
            ("/docs?type=invoice",         "Sales",           "Invoices"),
            ("/docs?type=purchase_order",  "Purchase Orders", "Supplier orders"),
            ("/crm",                       "Wholesale Accounts","B2B CRM"),
            ("/reports",                   "Reports",         "Analytics"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "electronics": {
        "kpis": [
            {"key": "inv_value",      "label": "Inventory Value",  "value_fn": "retail_total",      "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "cost_basis",     "label": "Cost Basis",       "value_fn": "cost_total",        "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "view_inventory_costs"},
            {"key": "low_stock",      "label": "Low / Out of Stock","value_fn": "low_stock_items",  "sub_fn": "items_at_zero_sub",     "href": "/inventory?filter=low_stock",                      "alert_fn": "low_stock_positive"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": None,                    "href": "/reports"},
            {"key": "pipeline",       "label": "Active Deals",     "value_fn": "active_deals_count", "sub_fn": None,                    "href": "/crm"},
        ],
        "quick_links": [
            ("/inventory",                "Stock",           "All inventory"),
            ("/inventory?filter=low_stock","Low Stock",       "At or below reorder"),
            ("/docs?type=invoice",         "Sales",           "Invoices"),
            ("/docs?type=purchase_order",  "Purchases",       "Supplier orders"),
            ("/crm",                       "Accounts",        "CRM"),
            ("/reports/ar-aging",          "AR Aging",        "Outstanding receivables"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "consulting": {
        "kpis": [
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "action_needed_sub",     "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": "ytd_sub",               "href": "/reports"},
            {"key": "pipeline",       "label": "Pipeline Value",   "value_fn": "deal_value_pipeline","sub_fn": "active_deals_sub",     "href": "/crm"},
            {"key": "subscriptions",  "label": "Retainer / Recurring","value_fn": "subscriptions_active","sub_fn": "active_subs_sub",  "href": "/subscriptions"},
            {"key": "ap_outstanding", "label": "AP Outstanding",   "value_fn": "ap_outstanding",    "sub_fn": "vendor_invoices_sub",   "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [
            {"key": "contacts",       "label": "Clients",          "value_fn": "total_contacts",    "sub_fn": None,                    "href": "/crm"},
            {"key": "deals_won",      "label": "Deals Won MTD",    "value_fn": "deals_won_mtd",     "sub_fn": None,                    "href": "/crm"},
        ],
        "quick_links": [
            ("/docs?type=invoice",         "Invoices",        "All invoices"),
            (_AR_OVERDUE_HREF,"Overdue",   "Past due invoices"),
            ("/crm",                       "Pipeline",        "CRM deals"),
            ("/subscriptions",             "Retainers",       "Recurring subscriptions"),
            ("/docs?type=purchase_order",  "Vendor Bills",    "AP"),
            ("/reports/ar-aging",          "AR Aging",        "Receivables aging"),
        ],
        "charts": ["ar_aging"],
        "show_activity": True,
        "hide_inventory": True,
    },
    "saas": {
        "kpis": [
            {"key": "subscriptions",  "label": "Active Subscriptions","value_fn": "subscriptions_active","sub_fn": "mrr_sub",          "href": "/subscriptions"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "failed_pending_sub",    "href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "Billing Issues",   "value_fn": "ar_overdue",        "sub_fn": "billing_issues_sub",    "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": "ytd_sub",               "href": "/reports"},
            {"key": "pipeline",       "label": "Pipeline",         "value_fn": "deal_value_pipeline","sub_fn": "active_deals_sub",     "href": "/crm"},
            {"key": "deals_won",      "label": "New Customers MTD","value_fn": "deals_won_mtd",     "sub_fn": None,                    "href": "/crm"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/subscriptions",             "Subscriptions",   "All subscriptions"),
            ("/docs?type=invoice",         "Invoices",        "Billing"),
            ("/crm",                       "Pipeline",        "CRM"),
            ("/reports",                   "Reports",         "Analytics"),
            ("/reports/ar-aging",          "AR Aging",        "Receivables"),
            (_AR_OVERDUE_HREF,"Billing Issues","Failed payments"),
        ],
        "charts": ["ar_aging"],
        "show_activity": True,
        "hide_inventory": True,
    },
    "property_rental": {
        "kpis": [
            {"key": "tenancies",      "label": "Active Tenancies", "value_fn": "subscriptions_active","sub_fn": "occupied_units_sub",  "href": "/subscriptions"},
            {"key": "rent_collected", "label": "Rent Collected MTD","value_fn": "revenue_mtd",       "sub_fn": "ytd_sub",               "href": "/reports"},
            {"key": "ar_overdue",     "label": "Overdue Rent",     "value_fn": "ar_overdue",        "sub_fn": "invoices_past_due_sub", "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "ar_outstanding", "label": "Total Receivable", "value_fn": "ar_outstanding",    "sub_fn": None,                    "href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "maintenance",    "label": "Maintenance Spend","value_fn": "ap_outstanding",    "sub_fn": "open_orders_sub",       "href": "/docs?type=purchase_order"},
            {"key": "pipeline",       "label": "Prospects",        "value_fn": "deal_value_pipeline","sub_fn": "active_deals_sub",     "href": "/crm"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/subscriptions",             "Tenancies",       "Active leases"),
            ("/docs?type=invoice",         "Invoices",        "Rent invoices"),
            (_AR_OVERDUE_HREF,"Overdue Rent","Past due rent"),
            ("/docs?type=purchase_order",  "Maintenance",     "Repair/maintenance orders"),
            ("/crm",                       "Prospects",       "CRM"),
            ("/reports/ar-aging",          "Rent Aging",      "Receivables aging"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
        "hide_inventory": True,
    },
    "wine_spirits": {
        "kpis": [
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "retail_total",      "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "cost_basis",     "label": "Cost Basis",       "value_fn": "cost_total",        "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "view_inventory_costs"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": "ytd_sub",               "href": "/reports"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",                "Stock",           "All stock"),
            ("/docs?type=invoice",         "Sales",           "Invoices"),
            ("/docs?type=purchase_order",  "Purchases",       "Supplier orders"),
            ("/crm",                       "Accounts",        "CRM"),
            ("/reports/ar-aging",          "AR Aging",        "Outstanding receivables"),
            ("/inventory?filter=low_stock","Low Stock",       "At or below reorder"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "cosmetics": {
        "kpis": [
            {"key": "expiring",       "label": "Expiring Soon",    "value_fn": "items_expiring_30d","sub_fn": "within_30d_sub",        "href": EXPIRING_PATH,                  "alert_fn": "expiring_positive"},
            {"key": "low_stock",      "label": "Low Stock",        "value_fn": "low_stock_items",   "sub_fn": "items_at_zero_sub",     "href": "/inventory?filter=low_stock",                      "alert_fn": "low_stock_positive"},
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "cost_total",        "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": "ytd_sub",               "href": "/reports"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",                "Stock",           "All inventory"),
            _EXPIRING_LINK,
            ("/inventory?filter=low_stock", "Low Stock",      "At or below reorder"),
            ("/docs?type=invoice",         "Sales",           "Invoices"),
            ("/docs?type=purchase_order",  "Purchases",       "Supplier orders"),
            ("/crm",                       "Accounts",        "CRM"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "agricultural": {
        "kpis": [
            {"key": "expiring",       "label": "Expiring Soon",    "value_fn": "items_expiring_30d","sub_fn": "within_30d_sub",        "href": EXPIRING_PATH,                  "alert_fn": "expiring_positive"},
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "cost_total",        "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "revenue_ytd",    "label": "Revenue YTD",      "value_fn": "revenue_ytd",       "sub_fn": "mtd_sub",               "href": "/reports"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",                "Stock",           "All stock"),
            (EXPIRING_PATH,"Expiring",   "Items expiring soon"),
            ("/docs?type=invoice",         "Sales",           "Invoices"),
            ("/docs?type=purchase_order",  "Purchases",       "Supplier orders"),
            ("/crm",                       "Buyers",          "CRM"),
            ("/reports",                   "Reports",         "Analytics"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "furniture": {
        "kpis": [
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "retail_total",      "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "cost_basis",     "label": "Cost Basis",       "value_fn": "cost_total",        "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "view_inventory_costs"},
            {"key": "low_stock",      "label": "Low Stock",        "value_fn": "low_stock_items",   "sub_fn": "items_at_zero_sub",     "href": "/inventory?filter=low_stock",                      "alert_fn": "low_stock_positive"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
            {"key": "pipeline",       "label": "Pipeline",         "value_fn": "deal_value_pipeline","sub_fn": "active_deals_sub",     "href": "/crm"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",                "Stock",           "All inventory"),
            ("/inventory?filter=low_stock","Low Stock",       "At or below reorder"),
            ("/docs?type=invoice",         "Invoices",        "Sales invoices"),
            ("/docs?type=purchase_order",  "Purchase Orders", "Supplier orders"),
            ("/crm",                       "Sales Pipeline",  "CRM deals"),
            ("/reports/ar-aging",          "AR Aging",        "Outstanding receivables"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "hardware": {
        "kpis": [
            {"key": "low_stock",      "label": "Low / Out of Stock","value_fn": "low_stock_items",  "sub_fn": "reorder_needed_sub",    "href": "/inventory?filter=low_stock",                      "alert_fn": "low_stock_positive"},
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "cost_total",        "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": "ytd_sub",               "href": "/reports"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",                "Stock",           "All inventory"),
            ("/inventory?filter=low_stock","Low Stock / Reorder","At or below reorder"),
            ("/docs?type=invoice",         "Sales",           "Invoices"),
            ("/docs?type=purchase_order",  "Purchases",       "Supplier orders"),
            ("/crm",                       "Accounts",        "CRM"),
            ("/reports",                   "Reports",         "Analytics"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "books_media": {
        "kpis": [
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "retail_total",      "sub_fn": "active_titles_sub",     "href": "/inventory"},
            {"key": "cost_basis",     "label": "Cost Basis",       "value_fn": "cost_total",        "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "view_inventory_costs"},
            {"key": "revenue_mtd",    "label": "Revenue MTD",      "value_fn": "revenue_mtd",       "sub_fn": "ytd_sub",               "href": "/reports"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "memo_out",       "label": "Consignment",      "value_fn": "memo_balance",      "sub_fn": "memo_count_sub",        "href": "/inventory?status=memo_out"},
            {"key": "pos_pending",    "label": "Orders Pending",   "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",                "Stock",           "All titles"),
            ("/docs?type=invoice",         "Sales",           "Invoices"),
            ("/docs?type=purchase_order",  "Orders / Returns","Purchase orders"),
            ("/crm",                       "Accounts",        "CRM"),
            ("/inventory?status=memo_out",  "Consignment",     "Publisher consignment"),
            ("/reports",                   "Reports",         "Analytics"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
    "automotive": {
        "kpis": [
            {"key": "low_stock",      "label": "Low Stock",        "value_fn": "low_stock_items",   "sub_fn": "items_at_zero_sub",     "href": "/inventory?filter=low_stock",                      "alert_fn": "low_stock_positive"},
            {"key": "stock_value",    "label": "Stock Value",      "value_fn": "retail_total",      "sub_fn": "active_items_sub",      "href": "/inventory"},
            {"key": "cost_basis",     "label": "Cost Basis",       "value_fn": "cost_total",        "sub_fn": "margin_pct_sub",        "href": "/inventory", "permission": "view_inventory_costs"},
            {"key": "ar_outstanding", "label": "AR Outstanding",   "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF,          "alert_fn": "ar_positive"},
            {"key": "ar_overdue",     "label": "AR Overdue",       "value_fn": "ar_overdue",        "sub_fn": "past_due_sub",          "href": _AR_OVERDUE_HREF,                "alert_fn": "ar_overdue_positive"},
            {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",    "href": "/docs?type=purchase_order"},
        ],
        "secondary_kpis": [],
        "quick_links": [
            ("/inventory",                "Stock",           "All parts/vehicles"),
            ("/inventory?filter=low_stock","Low Stock",       "At or below reorder"),
            ("/docs?type=invoice",         "Sales",           "Invoices"),
            ("/docs?type=purchase_order",  "Purchases",       "Supplier orders"),
            ("/crm",                       "Accounts",        "CRM"),
            ("/reports/ar-aging",          "AR Aging",        "Outstanding receivables"),
        ],
        "charts": ["inventory_cat", "ar_aging"],
        "show_activity": True,
    },
}

# Fallback config for blank/unknown verticals
_DEFAULT_CONFIG: dict = {
    "kpis": [
        {"key": "inv_value",      "label": "Inventory (active)",  "value_fn": "active_items_count","sub_fn": "total_items_sub",      "href": "/inventory"},
        {"key": "cost_basis",     "label": "Cost Value",          "value_fn": "cost_total",        "sub_fn": "at_cost_sub",          "href": "/inventory", "permission": "view_inventory_costs"},
        {"key": "retail_value",   "label": "Retail Value",        "value_fn": "retail_total",      "sub_fn": "at_retail_sub",        "href": "/inventory"},
        {"key": "ar_outstanding", "label": "AR Outstanding",      "value_fn": "ar_outstanding",    "sub_fn": "invoices_outstanding_sub","href": _AR_OUTSTANDING_HREF, "alert_fn": "ar_positive"},
        {"key": "revenue_mtd",    "label": "Revenue MTD",         "value_fn": "revenue_mtd",       "sub_fn": None,                   "href": "/reports/sales?preset=this_month&group_by=customer"},
        {"key": "pos_pending",    "label": "Purchase Orders Pending", "value_fn": "pending_pos_count", "sub_fn": "ap_outstanding_sub",   "href": "/docs?type=purchase_order"},
    ],
    "secondary_kpis": [],
    "quick_links": [
        ("/inventory",               "Inventory",       "View and manage stock"),
        ("/docs?type=invoice",        "Invoices",        "Sales invoices"),
        ("/docs?type=purchase_order", "Purchase Orders", "Supplier orders"),
        ("/crm",                      "Customers",       "CRM contacts"),
        ("/reports/ar-aging",         "AR Aging",        "Outstanding receivables"),
        ("/accounting",               "Accounting",      "Journal"),
    ],
    "charts": ["inventory_cat", "ar_aging"],
    "show_activity": True,
}


# ---------------------------------------------------------------------------
# KPI value/sub-label functions
# ---------------------------------------------------------------------------



def _kpi_values(kpis: dict, valuation: dict, doc_summary: dict,
                purchasing: dict, currency: str | None) -> dict:
    """Build a lookup of value_fn/sub_fn name -> rendered string."""
    inv = kpis.get("inventory", {})
    sales = kpis.get("sales", {})
    purch = kpis.get("purchasing", {})
    crm_data = kpis.get("crm", {})

    cost_total = to_decimal(inv.get("total_value_cost", valuation.get("cost_total", 0)))
    retail_total = to_decimal(inv.get("total_value_retail", valuation.get("retail_total", 0)))
    active_items = int(inv.get("total_items", valuation.get("active_item_count", valuation.get("item_count", 0))) or 0)
    total_items = int(valuation.get("item_count", active_items) or 0)
    items_expiring = int(inv.get("items_expiring_30d", 0) or 0)
    items_expired = int(inv.get("items_expired", 0) or 0)
    items_on_memo = int(inv.get("items_on_memo", 0) or 0)
    items_reserved = int(inv.get("items_reserved", 0) or 0)
    low_stock = int(inv.get("low_stock_items", 0) or 0)

    memo_balance = to_decimal(inv.get("memo_out_value", 0))
    memo_count = int(items_on_memo)

    ar_outstanding = to_decimal(sales.get("ar_outstanding", doc_summary.get("ar_outstanding", 0)))
    ar_overdue = to_decimal(sales.get("ar_overdue", 0))
    invoices_outstanding = int(sales.get("invoices_outstanding", 0) or 0)
    invoices_overdue = int(sales.get("invoices_overdue", 0) or 0)
    revenue_mtd = to_decimal(sales.get("revenue_mtd", 0))
    revenue_ytd = to_decimal(sales.get("revenue_ytd", 0))

    pending_pos = int(purch.get("pending_pos", purchasing.get("pending_pos", 0)) or 0)
    ap_outstanding = to_decimal(purch.get("ap_outstanding", purchasing.get("ap_outstanding", 0)))

    total_contacts = int(crm_data.get("total_contacts", 0) or 0)
    active_deals = int(crm_data.get("active_deals", 0) or 0)
    deals_won_mtd = int(crm_data.get("deals_won_mtd", 0) or 0)
    deal_value_pipeline = to_decimal(crm_data.get("deal_value_pipeline", 0))

    subscriptions_active = int(kpis.get("subscriptions", {}).get("active_count", 0) or 0)

    margin_percent = (retail_total - cost_total) / retail_total * 100 if retail_total > 0 else None
    margin_pct = t("dashboard.na") if margin_percent is None else f"{margin_percent:.1f}%"

    return {
        # value functions
        "memo_balance":         _fmt_money(memo_balance, currency),
        "retail_total":         _fmt_money(retail_total, currency),
        "cost_total":           _fmt_money(cost_total, currency),
        "ar_outstanding":       _fmt_money(ar_outstanding, currency),
        "ar_overdue":           _fmt_money(ar_overdue, currency),
        "pending_pos_count":    str(pending_pos),
        "ap_outstanding":       _fmt_money(ap_outstanding, currency),
        "revenue_mtd":          _fmt_money(revenue_mtd, currency),
        "revenue_ytd":          _fmt_money(revenue_ytd, currency),
        "active_items_count":   f"{active_items:,}",
        "low_stock_items":      f"{low_stock:,}",
        "items_expiring_30d":   f"{items_expiring:,}",
        "items_reserved":       f"{items_reserved:,}",
        "deal_value_pipeline":  _fmt_money(deal_value_pipeline, currency),
        "active_deals_count":   str(active_deals),
        "total_contacts":       f"{total_contacts:,}",
        "deals_won_mtd":        str(deals_won_mtd),
        "subscriptions_active": str(subscriptions_active),
        # sub-label functions - resolved through t() at render time so a
        # non-English request gets translated text; numeric values are
        # formatted first and interpolated as {n}/{amount}.
        "memo_count_sub":           t("dashboard.sub.memo_count", n=memo_count),
        "active_items_sub":         t("dashboard.sub.active_items", n=f"{active_items:,}"),
        "active_pieces_sub":        t("dashboard.sub.active_pieces", n=f"{active_items:,}"),
        "active_titles_sub":        t("dashboard.sub.active_titles", n=f"{active_items:,}"),
        "retail_total_sub":         t("dashboard.sub.retail_total", amount=_fmt_money(retail_total, currency)),
        "margin_pct_sub":           t("dashboard.sub.margin_pct", pct=margin_pct),
        "invoices_outstanding_sub": t("dashboard.sub.invoices_outstanding", n=invoices_outstanding),
        "past_due_sub":             t("dashboard.sub.past_due"),
        "ap_outstanding_sub":       t("dashboard.sub.ap_outstanding", amount=_fmt_money(ap_outstanding, currency)),
        "at_cost_sub":              t("dashboard.sub.at_cost"),
        "at_retail_sub":            t("dashboard.sub.at_retail"),
        "total_items_sub":          t("dashboard.sub.total_items", n=f"{total_items:,}"),
        "gross_sales_sub":          t("dashboard.sub.gross_sales"),
        "within_30d_sub":           t("dashboard.sub.n_expired", n=f"{items_expired:,}") if items_expired else t("dashboard.sub.within_30d"),
        "items_at_zero_sub":        t("dashboard.sub.items_at_zero"),
        "reorder_needed_sub":       t("dashboard.sub.reorder_needed"),
        "ytd_sub":                  t("dashboard.sub.ytd", amount=_fmt_money(revenue_ytd, currency)),
        "mtd_sub":                  t("dashboard.sub.mtd", amount=_fmt_money(revenue_mtd, currency)),
        "active_deals_sub":         t("dashboard.sub.active_deals", n=active_deals),
        "active_subs_sub":          t("dashboard.sub.active_subs"),
        "mrr_sub":                  t("dashboard.sub.active_subs"),
        "failed_pending_sub":       t("dashboard.sub.failed_pending"),
        "billing_issues_sub":       t("dashboard.sub.billing_issues"),
        "occupied_units_sub":       t("dashboard.sub.occupied_units"),
        "invoices_past_due_sub":    t("dashboard.sub.invoices_past_due", n=invoices_overdue),
        "open_orders_sub":          t("dashboard.sub.open_orders", n=pending_pos),
        "action_needed_sub":        t("dashboard.sub.action_needed"),
        "vendor_invoices_sub":      t("dashboard.sub.vendor_invoices", n=pending_pos),
        "memo_exposure_high":       memo_balance > retail_total * Decimal("0.4") if retail_total > 0 else False,
        # alert functions (bool values keyed by fn name)
        "ar_positive":          ar_outstanding > 0,
        "ar_overdue_positive":  ar_overdue > 0,
        "memo_positive":        memo_balance > 0,
        "expiring_positive":    items_expiring > 0 or items_expired > 0,
        "low_stock_positive":   low_stock > 0,
    }


# ---------------------------------------------------------------------------
# Route setup
# ---------------------------------------------------------------------------

def setup_routes(app):

    @app.get("/dashboard")
    async def dashboard(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)

        try:
            company, kpis_data, valuation, doc_summary, companies = await _load_dashboard(token)
        except APIError as e:
            api.raise_if_signed_out(e)
            if e.status == 404:
                return RedirectResponse("/setup", status_code=302)
            return await base_shell(
                page_header(t("page.dashboard")),
                Div(t("dashboard.error_loading", detail=e.detail), cls="error-banner"),
                title=page_title("nav.dashboard"),
                nav_active="dashboard",
                request=request,
            )
        except Exception as e:
            import logging as _log
            _log.getLogger(__name__).exception("Dashboard load failed: %s", e)
            return await base_shell(
                page_header(t("page.dashboard")),
                Div(t("dashboard.error_loading", detail=type(e).__name__), cls="error-banner"),
                title=page_title("nav.dashboard"),
                nav_active="dashboard",
                request=request,
            )

        settings = company.get("settings") or {}
        role = _get_role(request)
        lang = get_lang(request)
        if not _role_has_permission(settings, role, "view_dashboards"):
            return await base_shell(
                page_header(t("page.dashboard", lang)),
                Div(t("perm.page_no_access", lang), cls="error-banner"),
                title=page_title("nav.dashboard"),
                nav_active="dashboard",
                request=request,
            )

        try:
            ar_aging = await api.get_ar_aging(token)
        except APIError as e:
            # A role that cannot view financial reports gets no AR aging card at all.
            api.raise_if_signed_out(e)
            ar_aging = None if e.status == 403 else {"buckets": {}}

        try:
            activities = await api.get_activity(token, limit=30)
        except Exception:
            activities = []

        # The category names the inventory tabs show, so the chart reads the same.
        category_names = await api.get_category_labels(token)

        vertical = company.get("vertical") or ""
        cfg = _VERTICAL_CONFIGS.get(vertical, _DEFAULT_CONFIG)
        currency = company.get("currency")

        purchasing_data = kpis_data.get("purchasing", {})
        values = _kpi_values(kpis_data, valuation, doc_summary, purchasing_data, currency)

        # Strip margin sub-text unless the caller may see costs.
        if not _role_has_permission(settings, role, "view_inventory_costs"):
            values.pop("margin_pct_sub", None)
        # The "Bring in your data" card and the star ask share one slot and never show
        # together; the star also waits for 10 days of use (counted in the browser).
        welcome = await _getting_started_card(token, settings, role)
        if welcome is None and _role_has_permission(settings, role, "manage_company_settings"):
            welcome = star_supporter_card()
        return await base_shell(
            page_header(t("page.dashboard", lang)),
            Script("window.celerpUseDays && window.celerpUseDays(true);"),
            _finish_setup_banner(company, settings, role),
            _older_stock_banner(settings, role),
            _tax_upgrade_banner(settings, role),
            await fund_waiting_banner(token, settings, role),
            welcome or "",
            await _demo_note(token, settings, role),
            _kpi_grid(cfg, values, role=role, settings=settings),
            _secondary_kpi_grid(cfg, values, role=role, settings=settings),
            _charts_section(cfg, valuation, ar_aging,
                            kpis_data.get("sales", {}).get("revenue_trend", []), currency,
                            category_names, kpis_data.get("sales", {}).get("revenue_without_rate", 0)),
            _activity_feed(activities, category_names, can_open(company, "celerp-docs")) if cfg.get("show_activity") else "",
            _quick_links(cfg),
            title=f"{t('nav.dashboard')} - {company.get('name', '')}",
            nav_active="dashboard",
            companies=companies,
            lang=lang,
            request=request,
        )

    @app.post("/dashboard/getting-started/dismiss")
    async def dismiss_getting_started(request: Request):
        """Close the card. Without "Don't show this again" ticked nothing is saved and
        the next dashboard load shows it again; ticked, it is hidden for this company.
        Undo is not offered: everything on it stays one click away (each list page's
        Import button, Settings > Backup to restore, Add company to move books in)."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if not (await request.form()).get("forever"):
            return ""
        try:
            company = await api.get_company(token)
            await api.patch_company(token, {"getting_started_dismissed": True})
        except APIError as e:
            return Div(e.detail, cls="error-banner", id="getting-started-card")
        settings = company.get("settings") or {}
        if _role_has_permission(settings, _get_role(request), "manage_company_settings"):
            return star_supporter_card()
        return ""

    @app.post("/dashboard/finish-setup/dismiss")
    async def dismiss_finish_setup(request: Request):
        """Close the "Finish setup" banner for this company. Only the role that sees it
        (manage_company_lifecycle) may close it. Undo is not offered: the banner only
        points at the business type, which stays one click away in Settings > General."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            company = await api.get_company(token)
            if not _role_has_permission(company.get("settings") or {}, _get_role(request),
                                        "manage_company_lifecycle"):
                return Div(t("dashboard.finish_setup_owner_only"), cls="error-banner", id="finish-setup-banner")
            await api.patch_company(token, {"finish_setup_dismissed": True})
        except APIError as e:
            return Div(e.detail, cls="error-banner", id="finish-setup-banner")
        return ""

    @app.post("/settings/taxes/upgrade-notice/dismiss")
    async def dismiss_tax_upgrade(request: Request):
        """Close the tax codes upgrade banner for every user of the company, leaving Undo in its place."""
        try:
            await api.dismiss_tax_upgrade_notice(_token(request))
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(e.detail, cls="error-banner", id="tax-upgrade-banner")
        return _tax_upgrade_closed()

    @app.post("/settings/taxes/upgrade-notice/undo")
    async def undo_dismiss_tax_upgrade(request: Request):
        """Show the closed tax codes upgrade banner again, for every user of the company."""
        token = _token(request)
        try:
            await api.dismiss_tax_upgrade_notice(token, dismissed=False)
            settings = (await api.get_company(token)).get("settings") or {}
        except APIError as e:
            api.raise_if_signed_out(e)
            return Div(e.detail, cls="error-banner", id="tax-upgrade-banner")
        return _tax_upgrade_banner(settings, _get_role(request)) or ""

    @app.post("/dashboard/older-stock/dismiss")
    async def dismiss_older_stock(request: Request):
        """Close the older stock banner for the placement it reports. Undo is not offered:
        the placement stays one click away in Settings > Accounting > Older stock."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            company = await api.get_company(token)
            placed = (company.get("settings") or {}).get("older_stock_placed")
            if placed:
                await api.patch_company(token, {"older_stock_banner_dismissed": placed})
        except APIError as e:
            return Div(e.detail, cls="error-banner", id="older-stock-banner")
        return ""

    @app.get("/history")
    async def history_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        from ui.routes.settings import _check_permission
        denied = await _check_permission(request, "view_dashboards", page_view=True)
        if denied:
            return denied

        q = request.query_params.get("q", "")
        date_from = request.query_params.get("date_from", "")
        date_to = request.query_params.get("date_to", "")
        try:
            page = max(1, int(request.query_params.get("page", "1")))
        except ValueError:
            page = 1
        per_page = 50

        try:
            result, company = await asyncio.gather(
                api.search_activity(token, q=q, date_from=date_from, date_to=date_to, page=page, per_page=per_page),
                api.get_company(token))
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            return await base_shell(page_header(t("dashboard.activity_history")), load_error(api.error_message(e)),
                                    title=page_title("dashboard.activity_history"), nav_active="dashboard", request=request)
        category_names = await api.get_category_labels(token)

        activities = result.get("activities", [])
        total = result.get("total", 0)
        pages = result.get("pages", 1)

        from ui.components.activity import activity_table
        from ui.components.table import pagination

        extra_parts = {}
        if q:
            extra_parts["q"] = q
        if date_from:
            extra_parts["date_from"] = date_from
        if date_to:
            extra_parts["date_to"] = date_to
        extra = _urlencode(extra_parts)

        from ui.components.list_page import filter_field, filter_panel
        filters = filter_panel(
            "/history",
            filter_field(t("label.search"), Input(type="search", name="q", value=q,
                                                  placeholder=t("dashboard.search_events"), cls="search-input"),
                         field_id="history-q", wide=True),
            filter_field(t("filter.from"), Input(type="date", name="date_from", value=date_from,
                                                 cls="form-input form-input--sm date-input"),
                         field_id="history-from"),
            filter_field(t("filter.to"), Input(type="date", name="date_to", value=date_to,
                                               cls="form-input form-input--sm date-input"),
                         field_id="history-to"),
            reset_href="/history", submit_label=t("label.search"),
        )

        table = activity_table(activities, title="", section_cls="", category_names=category_names,
                               docs_on=can_open(company, "celerp-docs"))

        pager = pagination(page, total, per_page, "/history", extra) if pages > 1 else ""

        return await base_shell(
            page_header(t("dashboard.activity_history"),
                        A(t("dashboard.back_dashboard"), href="/dashboard", cls="btn btn--secondary")),
            Div(
                filters,
                P(t("dashboard.events_found", n=f"{total:,}"), cls="result-count") if q or date_from or date_to else "",
                table,
                pager,
                cls="page-body",
            ),
            title=page_title("dashboard.activity_history"),
            nav_active="dashboard",
            request=request,
        )


# The list pages the card links to: label key, page, who sees its Import button, and
# how the page's own list is read to tell real records from the samples setup adds.
def _is_demo(item: dict) -> bool:
    return str(item.get("sku") or "").startswith("DEMO-")


def _real_items(page: dict) -> bool:
    demo = sum(1 for i in page.get("items") or [] if _is_demo(i))
    return (page.get("total") or 0) > demo


async def _demo_note(token: str, settings: dict, role: str) -> FT | str:
    """The figures below count setup's [DEMO] samples while any untouched ones are
    left, so say so next to them, for everyone who sees the figures, with a link to
    the list of them for the roles that may delete items. Nothing when the items cannot be read: the
    note never claims samples it has not seen."""
    try:
        page = await api.list_items(token, {"filter": DEMO_ITEMS_FILTER, "limit": 1})
    except APIError:
        return ""
    if not page.get("total"):
        return ""
    link = (A(t("dashboard.remove_demo_items"), href=DEMO_ITEMS_URL, id="remove-demo-items")
            if _role_has_permission(settings, role, "adjust_inventory") else "")
    return Div(Span(icon("info"), cls="info-banner-icon"), Span(t("dashboard.demo_note"), " ", link),
               cls="info-banner", id="demo-note")


def _real_contacts(page: dict) -> bool:
    own = sum(1 for c in page.get("items") or [] if c.get("is_self"))
    return (page.get("total") or 0) > own


def _real_docs(page: dict) -> bool:
    return (page.get("total") or 0) > 0


_IMPORT_TARGETS = (
    ("dashboard.getting_started_products", "/inventory",
     lambda s, r: _role_has_permission(s, r, "import_export_data"),
     lambda tok: api.list_items(tok, {"status": "all", "limit": 50}), _real_items),
    ("dashboard.getting_started_contacts", "/contacts/customers",
     lambda s, r: _role_has_permission(s, r, "import_export_data"),
     lambda tok: api.list_contacts(tok, {"limit": 5}), _real_contacts),
    ("dashboard.getting_started_documents", "/docs",
     can_import_documents,
     lambda tok: api.list_docs(tok, {"limit": 1}), _real_docs),
)


def _getting_started_ai_line(settings: dict, role: str) -> FT | str:
    """Points people who may use the AI assistant at /ai with a button."""
    if not _role_has_permission(settings, role, "use_ai_assistant"):
        return ""
    return P(A(t("dashboard.getting_started_ai"), href="/ai", cls="btn btn--primary"),
             cls="getting-started-ai")


async def _getting_started_card(token: str, settings: dict, role: str) -> FT | None:
    """Shown to people who manage the company, until it is dismissed or the company
    holds a real product, contact or document (setup's [DEMO] items and the company's
    own contact do not count). A list the API cannot serve (module off: 404, no view
    right: 403) drops its link; any other failure hides the card rather than guess."""
    if settings.get("getting_started_dismissed"):
        return None
    if not _role_has_permission(settings, role, "manage_company_settings"):
        return None
    pages = await asyncio.gather(*(load(token) for *_, load, _ in _IMPORT_TARGETS),
                                 return_exceptions=True)
    links = []
    for (label, href, allowed, _, is_real), page in zip(_IMPORT_TARGETS, pages):
        if isinstance(page, APIError) and page.status in (403, 404):
            continue
        if isinstance(page, BaseException):
            return None
        if is_real(page):
            return None
        if allowed(settings, role):
            links.append(A(import_icon(), t(label),
                           href=safe_url(f"{href}?hint=import"), cls="getting-started-link"))
    if not links:
        return None
    options = ""
    if _role_has_permission(settings, role, "manage_company_lifecycle"):
        options = start_options(restore_href=_RESTORE.base, move_href=_MIGRATE.base,
                                sources=await supported_sources())
    return Div(
        Div(
            H2(t("dashboard.getting_started_title"), cls="section-title"),
            Div(
                Label(Input(type="checkbox", id="getting-started-forever", name="forever", value="1",
                            cls="form-checkbox"),
                      t("dashboard.getting_started_forever"), cls="form-label--inline getting-started-forever"),
                Button("×", id="getting-started-dismiss", type="button", cls="getting-started-dismiss",
                       title=t("settings.dismiss"), aria_label=t("settings.dismiss"),
                       hx_post="/dashboard/getting-started/dismiss", hx_include="#getting-started-forever",
                       hx_target="#getting-started-card", hx_swap="outerHTML"),
                cls="getting-started-close",
            ),
            cls="getting-started-head",
        ),
        P(t("dashboard.getting_started_from_spreadsheet"), cls="getting-started-lead"),
        Div(*links, cls="getting-started-links"),
        _getting_started_ai_line(settings, role),
        P(t("dashboard.getting_started_where"), cls="getting-started-note"),
        options,
        raw_html("<!-- /getting-started-card -->"),
        id="getting-started-card",
        cls="getting-started-card",
    )


def _finish_setup_banner(company: dict, settings: dict, role: str) -> FT | str:
    """A company whose setup stopped after the account was made points the one person who
    can finish it at the retry page, until they close it."""
    if (setup_finished(company) or settings.get("finish_setup_dismissed")
            or not _role_has_permission(settings, role, "manage_company_lifecycle")):
        return ""
    return Div(Span(icon("info"), cls="info-banner-icon"),
               A(t("dashboard.finish_setup"), href="/setup/company"),
               Button("×", type="button", cls="getting-started-dismiss info-banner-close",
                      title=t("settings.dismiss"), aria_label=t("settings.dismiss"),
                      hx_post="/dashboard/finish-setup/dismiss",
                      hx_target="#finish-setup-banner", hx_swap="outerHTML"),
               cls="info-banner", id="finish-setup-banner")


def _older_stock_banner(settings: dict, role: str) -> FT | str:
    """Older stock placed automatically on an inventory account is shown to those who keep
    the books until they close it; a later placement shows it again."""
    placed = settings.get("older_stock_placed")
    if (not placed or settings.get("older_stock_banner_dismissed") == placed
            or not _role_has_permission(settings, role, "manage_accounting")):
        return ""
    return Div(Span(icon("info"), cls="info-banner-icon"),
               Span(t("dashboard.older_stock_placed"), " ",
                    A(t("dashboard.older_stock_review"), href="/settings/accounting?tab=older-stock")),
               Button("×", type="button", cls="getting-started-dismiss info-banner-close",
                      title=t("settings.dismiss"), aria_label=t("settings.dismiss"),
                      hx_post="/dashboard/older-stock/dismiss",
                      hx_target="#older-stock-banner", hx_swap="outerHTML"),
               cls="info-banner", id="older-stock-banner")


def _tax_upgrade_banner(settings: dict, role: str) -> FT | str:
    """What the tax codes upgrade needs the company to check, each linked to its page, shown to
    admins until one of them closes it; hidden when nothing is left to check."""
    items = tax_upgrade_links(settings)
    if (not items or settings.get("upgrade_notice_dismissed")
            or not _role_has_permission(settings, role, "manage_company_settings")):
        return ""
    return Div(Span(icon("info"), cls="info-banner-icon"),
               Span(t("dashboard.tax_upgrade"), *items),
               Button("×", type="button", cls="getting-started-dismiss info-banner-close",
                      title=t("settings.dismiss"), aria_label=t("settings.dismiss"),
                      hx_post="/settings/taxes/upgrade-notice/dismiss",
                      hx_target="#tax-upgrade-banner", hx_swap="outerHTML"),
               cls="info-banner", id="tax-upgrade-banner")


def _tax_upgrade_closed() -> FT:
    """In place of the closed banner: where its checks stay listed, and Undo to show it again."""
    return Div(Span(icon("info"), cls="info-banner-icon"),
               Span(t("dashboard.tax_upgrade_hidden")),
               Button(t("btn.undo"), type="button", cls="btn btn--xs btn--secondary ml-sm",
                      hx_post="/settings/taxes/upgrade-notice/undo",
                      hx_target="#tax-upgrade-banner", hx_swap="outerHTML"),
               cls="info-banner", id="tax-upgrade-banner")


async def _load_dashboard(token: str):
    company = await api.get_company(token)

    async def _safe(coro, default):
        try:
            return await coro
        except (APIError, Exception):
            return default

    valuation = await _safe(api.get_valuation(token), {})
    doc_summary = await _safe(api.get_doc_summary(token), {})
    memo_doc_summary = await _safe(api.get_doc_summary(token, {"doc_type": "memo"}), {})
    doc_summary = {**doc_summary, **memo_doc_summary}
    kpis_data = await _safe(api.get_dashboard_kpis(token), {})
    try:
        companies_resp = await api.my_companies(token)
        companies = companies_resp.get("items", []) if isinstance(companies_resp, dict) else companies_resp
    except APIError:
        companies = []
    return company, kpis_data, valuation, doc_summary, companies


# ---------------------------------------------------------------------------
# KPI rendering
# ---------------------------------------------------------------------------

def _kpi_card(spec: dict, values: dict) -> FT:
    label = _dl(spec["label"])
    value_key = spec["value_fn"]
    sub_key = spec.get("sub_fn")
    href = spec.get("href")
    alert_key = spec.get("alert_fn")

    value_str = values.get(value_key, "-")
    sub_str = values.get(sub_key, "") if sub_key else ""
    is_alert = bool(values.get(alert_key)) if alert_key else False

    card_cls = "kpi-card" + (" kpi-card--alert" if is_alert else "")
    inner = Div(
        P(label, cls="kpi-label"),
        P(value_str, cls="kpi-value"),
        P(sub_str, cls="kpi-sub") if sub_str else "",
    )
    if href:
        return A(inner, href=safe_url(href), cls=card_cls)
    return Div(inner, cls=card_cls)


def _kpi_grid(cfg: dict, values: dict, role: str = "owner", settings: dict | None = None) -> FT:
    cards = [_kpi_card(spec, values) for spec in cfg.get("kpis", [])
             if "permission" not in spec or _role_has_permission(settings, role, spec["permission"])]
    return Div(*cards, cls="kpi-grid")


def _secondary_kpi_grid(cfg: dict, values: dict, role: str = "owner", settings: dict | None = None) -> FT:
    secondary = cfg.get("secondary_kpis", [])
    if not secondary:
        return ""
    cards = [_kpi_card(spec, values) for spec in secondary
             if "permission" not in spec or _role_has_permission(settings, role, spec["permission"])]
    if not cards:
        return ""
    return Div(*cards, cls="kpi-grid kpi-grid--secondary")


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------

_MONTH_ABBR = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
_CUR_SYMBOLS = {"USD": "$", "CAD": "$", "AUD": "$", "NZD": "$", "EUR": "€", "GBP": "£", "JPY": "¥"}


_CHART_EMPTY_ICONS = {
    "line": raw_html('<svg width="46" height="46" viewBox="0 0 46 46" fill="none" stroke="currentColor" '
             'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
             '<path d="M7 7 v32 h32" opacity="0.4"/><path d="M12 31 l8 -7 l6 4 l12 -14"/></svg>'),
    "check": raw_html('<svg width="46" height="46" viewBox="0 0 46 46" fill="none" stroke="currentColor" '
              'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
              '<circle cx="23" cy="23" r="16" opacity="0.4"/><path d="M15 23 l5 5 l11 -12"/></svg>'),
    "bars": raw_html('<svg width="46" height="46" viewBox="0 0 46 46" fill="none" stroke="currentColor" '
             'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
             '<path d="M7 7 v32 h32" opacity="0.4"/>'
             '<rect x="13" y="25" width="5" height="10" fill="currentColor" stroke="none" opacity="0.65"/>'
             '<rect x="22" y="19" width="5" height="16" fill="currentColor" stroke="none" opacity="0.65"/>'
             '<rect x="31" y="29" width="5" height="6" fill="currentColor" stroke="none" opacity="0.65"/></svg>'),
}


def _chart_empty(title_key: str, sub_key: str, icon: str) -> FT:
    """A polished empty-state for a chart with no data yet, so a brand-new dashboard
    reads as complete (and self-explanatory) rather than broken or blank."""
    return Div(
        _CHART_EMPTY_ICONS.get(icon, _CHART_EMPTY_ICONS["line"]),
        P(t(title_key), cls="chart-empty-title"),
        P(t(sub_key), cls="chart-empty-sub"),
        cls="chart-empty",
    )


def _charts_section(cfg: dict, valuation: dict, ar_aging: dict | None,
                    revenue_trend: list | None = None, currency: str | None = None,
                    category_names: dict | None = None, revenue_without_rate: int = 0) -> FT:
    import json
    show_charts = cfg.get("charts", [])

    # Revenue trend (full-width line chart) — shown whenever there is any invoiced revenue.
    revenue_trend = revenue_trend or []
    rev_has_data = any(to_float(p.get("total", 0) or 0) > 0 for p in revenue_trend)
    rev_labels = [_MONTH_ABBR[int(p["month"][5:7])] for p in revenue_trend] if rev_has_data else []
    rev_data = [to_float(p.get("total", 0) or 0) for p in revenue_trend] if rev_has_data else []
    cur_sym = _CUR_SYMBOLS.get((currency or "USD").upper(), "")

    # Open credits are negative, so a bucket can net below zero: any non-zero bucket is data.
    buckets = (ar_aging or {}).get("buckets", {})
    ar_has_data = any(to_float(v or 0) != 0 for v in buckets.values())
    ar_labels = [t("reports.aging_current") if k == "current" else k for k in buckets] if ar_has_data else []
    ar_data = [to_float(v) for v in buckets.values()] if ar_has_data else []

    # Category keys are schema slugs; chart them under the inventory tabs' display names.
    names = category_names or {}
    cats: dict = {}
    for key, count in valuation.get("category_counts", {}).items():
        cats[names.get(key, key)] = cats.get(names.get(key, key), 0) + int(count or 0)
    # Items with no category are still stock: chart them under their own bar.
    uncategorized = int(valuation.get("total_scoped_count") or 0) - sum(int(v or 0) for v in cats.values())
    if uncategorized > 0:
        cats[t("label.uncategorized")] = uncategorized
    cat_has_data = any(int(v or 0) > 0 for v in cats.values())
    cat_labels = list(cats.keys()) if cat_has_data else []
    cat_data = [int(v) for v in cats.values()] if cat_has_data else []

    # The revenue card always shows — with an empty-state when there is no invoiced
    # revenue yet — so the first page a customer lands on never looks broken or bare.
    revenue_card = Div(
        H3(t("page.revenue_last_6_months"), cls="chart-title"),
        Div(Canvas(id="chart-revenue-trend"), cls="chart-line-wrap") if rev_has_data
        else _chart_empty("page.no_revenue_title", "page.no_revenue_sub", "line"),
        Div(t("chip.not_in_totals", n=revenue_without_rate), cls="doc-summary-item doc-summary-alert")
        if revenue_without_rate else "",
        cls="chart-card chart-card--wide",
    )

    chart_cards = []
    if "ar_aging" in show_charts and ar_aging is not None:
        chart_cards.append(
            Div(
                H3(t("page.ar_aging"), cls="chart-title"),
                Canvas(id="chart-ar-aging", width="300", height="300") if ar_has_data
                else _chart_empty("page.no_receivables_title", "page.no_receivables_sub", "check"),
                cls="chart-card",
            )
        )
    if "inventory_cat" in show_charts:
        chart_cards.append(
            Div(
                H3(t("page.inventory_by_category"), cls="chart-title"),
                Canvas(id="chart-inventory-cat", width="400", height="300") if cat_has_data
                else _chart_empty("page.no_inventory_title", "page.no_inventory_sub", "bars"),
                cls="chart-card",
            )
        )

    chart_init = """
    (function () {
    var CFG = JSON.parse(document.currentScript.dataset.cfg);
    function initDashboardCharts() {
      var REV_DATA = CFG.revData, AR_LABELS = CFG.arLabels, CAT_LABELS = CFG.catLabels, CUR_SYM = CFG.curSym;
      if (typeof Chart === 'undefined') { setTimeout(initDashboardCharts, 100); return; }
      var style = getComputedStyle(document.documentElement);
      var colors = [
        style.getPropertyValue('--c-chart-1').trim() || '#4f8ef7',
        style.getPropertyValue('--c-chart-2').trim() || '#f7c948',
        style.getPropertyValue('--c-chart-3').trim() || '#e05252',
        style.getPropertyValue('--c-chart-4').trim() || '#5ec269',
        style.getPropertyValue('--c-chart-5').trim() || '#b07ce8',
        style.getPropertyValue('--c-chart-6').trim() || '#e8913c'
      ];
      var textColor = style.getPropertyValue('--c-text').trim() || '#ccc';
      var gridColor = style.getPropertyValue('--c-border').trim() || '#333';

      var revCtx = document.getElementById('chart-revenue-trend');
      if (revCtx && REV_DATA.length > 0) {
        var rg = revCtx.getContext('2d').createLinearGradient(0, 0, 0, 230);
        rg.addColorStop(0, 'rgba(79,142,247,0.30)');
        rg.addColorStop(1, 'rgba(79,142,247,0.00)');
        new Chart(revCtx, {
          type: 'line',
          data: { labels: CFG.revLabels, datasets: [{
            label: CFG.revLabel, data: CFG.revData, borderColor: colors[0], backgroundColor: rg,
            fill: true, tension: 0.35, borderWidth: 2.5, pointRadius: 3,
            pointBackgroundColor: colors[0], pointBorderColor: '#fff', pointBorderWidth: 1.5 }] },
          options: {
            responsive: true, maintainAspectRatio: false,
            plugins: {
              legend: { display: false },
              tooltip: { callbacks: { label: function(c) { return CUR_SYM + c.parsed.y.toLocaleString(); } } }
            },
            scales: {
              y: { beginAtZero: true, ticks: { color: textColor, callback: function(v) { return CUR_SYM + v.toLocaleString(); } }, grid: { color: gridColor } },
              x: { ticks: { color: textColor }, grid: { display: false } }
            }
          }
        });
      }

      var arCtx = document.getElementById('chart-ar-aging');
      if (arCtx && AR_LABELS.length > 0) {
        new Chart(arCtx, {
          type: 'bar',
          data: { labels: CFG.arLabels, datasets: [{ data: CFG.arData, backgroundColor: colors }] },
          options: {
            responsive: true,
            scales: {
              y: { beginAtZero: true, ticks: { color: textColor, callback: function(v) { return CUR_SYM + v.toLocaleString(); } }, grid: { color: gridColor } },
              x: { ticks: { color: textColor }, grid: { display: false } }
            },
            plugins: { legend: { display: false } }
          }
        });
      }

      var catCtx = document.getElementById('chart-inventory-cat');
      if (catCtx && CAT_LABELS.length > 0) {
        new Chart(catCtx, {
          type: 'bar',
          data: { labels: CFG.catLabels, datasets: [{ label: CFG.catLabel, data: CFG.catData, backgroundColor: colors[0] }] },
          options: {
            indexAxis: 'y', responsive: true,
            scales: { x: { beginAtZero: true, ticks: { color: textColor, precision: 0 }, grid: { color: gridColor } }, y: { ticks: { color: textColor }, grid: { display: false } } },
            plugins: { legend: { display: false } }
          }
        });
      }
    }
    initDashboardCharts();
    })();
    """
    chart_cfg = js_value({"revData": rev_data, "revLabels": rev_labels, "revLabel": t("acct.section_revenue"),
                          "curSym": str(cur_sym), "arLabels": ar_labels, "arData": ar_data,
                          "catLabels": cat_labels, "catLabel": t("th.items"), "catData": cat_data})

    return Div(
        H2(t("page.charts"), cls="section-title"),
        revenue_card,
        Div(*chart_cards, cls="charts-grid"),
        Script(src=static_url("vendor/chartjs/chart.umd.min.js")),
        Script(chart_init, data_cfg=chart_cfg),
        cls="charts-section",
    )


# ---------------------------------------------------------------------------
# Activity feed
# ---------------------------------------------------------------------------

def _activity_feed(activities: list[dict], category_names: dict, docs_on: bool) -> FT:
    from ui.components.activity import activity_table
    if not activities:
        return ""
    return activity_table(activities, max_display=15, history_url="/history", category_names=category_names,
                          docs_on=docs_on)



# ---------------------------------------------------------------------------
# Quick links
# ---------------------------------------------------------------------------

def _quick_links(cfg: dict) -> FT:
    links = cfg.get("quick_links", [])
    if not links:
        return ""
    return Div(
        H2(t("page.quick_links"), cls="section-title"),
        Div(
            *[
                A(
                    Strong(_dl(label)),
                    P(_dl(desc), cls="quick-link-desc"),
                    href=safe_url(href),
                    cls="quick-link-card",
                )
                for href, label, desc in links
            ],
            cls="quick-links-grid",
        ),
        cls="quick-links-section",
    )
