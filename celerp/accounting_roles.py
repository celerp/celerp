# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Posting roles - the accounts automatic accounting posts new recognition to.

A role is a company's current default account for one kind of new economic
recognition (a receivable, a sale, stock bought in). It is never the identity of
an account: once a balance exists, its lifecycle continues on the account it was
recognized on, whatever the role points at later.

This module owns the role vocabulary and the account-type rules a target must
satisfy. It knows nothing about the accounts table; the accounting module checks
targets against the chart (celerp.services.journal_accounts).

AccountControl (celerp.importers.schema) is a different concept: it describes a
SOURCE system's account semantics during migration, and several source accounts
may share one control. It is not collapsed into AccountRole.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal

from celerp import compliance
from fastapi import HTTPException

from celerp.compat import StrEnum

# Bumped when a release adds a role. Older companies and backups stay readable:
# an unmapped role only fails the operation that needs it.
POSTING_ROLES_SCHEMA = 5

# Company.settings keys. ``posting_roles`` is the current target per role;
# ``posting_role_scopes`` is every account that has legitimately served the role,
# kept for historical readers and never used as a posting fallback.
ROLES_KEY = "posting_roles"
SCOPES_KEY = "posting_role_scopes"
SCHEMA_KEY = "posting_roles_schema"
# The accounts a migrated company's source books marked as its controls, per role,
# in import order. A migration fills it; finishing the migration maps the roles from it.
SOURCE_CONTROLS_KEY = "posting_source_controls"

# The item-state field holding the inventory account a lot's value sits in.
LOT_ACCOUNT_FIELD = "inventory_account_code"
# The item-state field holding the revenue account the item's sales are credited to,
# when it is not its category's or the sales revenue account (journal_accounts.income_account_of).
INCOME_ACCOUNT_FIELD = "income_account"
# The item-state flag that defers the item's sales: its lines credit deferred revenue and
# recognize over their service period (celerp.services.recognition). Absent means off.
RECOGNIZE_FIELD = "recognize_over_service_period"
# The item-state field holding the account a consigned lot's sale is owed to the
# consignor on, recorded when the lot is first sold. A consigned lot is not the
# company's stock, so it has no inventory account until the company buys it.
CONSIGNOR_PAYABLE_FIELD = "consignor_payable_code"
# The item-state field holding the consignor a consigned lot belongs to: the contact of
# the consignment it was received on. Every posting to the consignor payable names it.
CONSIGNOR_FIELD = "consignor_id"
# The event-metadata key naming the lot a new lot takes its cost from (goods back on a
# credit note come in at the cost of the lot that was sold).
VALUED_FROM_KEY = "valued_from"
# Company.settings key set once every lot's stock records its inventory account or has
# been left for the user to place (celerp.services.lot_origin). A company without it
# predates lots recording their account.
INVENTORY_ORIGIN_KEY = "inventory_origin_schema"
INVENTORY_ORIGIN_SCHEMA = 1
# The item-state field set while an archived or expired lot still holds the company's
# stock (celerp.services.lot_origin.in_stock). Only the system writes it.
ON_BOOKS_FIELD = "inventory_on_books"

# Settings > Accounting, which only those who manage accounting can use: a notice
# linking into it is listed with no link to anyone else (notifications.service.link_for).
ACCOUNTING_SETTINGS_PATH = "/settings/accounting"
# Where a user fixes a missing or invalid role.
POSTING_ACCOUNTS_PATH = f"{ACCOUNTING_SETTINGS_PATH}?tab=posting-accounts"
# Where a user moves the lock date.
PERIOD_LOCK_PATH = f"{ACCOUNTING_SETTINGS_PATH}?tab=period-lock"
# Where a user posts the withholding corrections of bills from before tax codes (the API
# serves them under the same path).
WITHHOLDING_CORRECTIONS_PATH = "/settings/taxes/withholding-corrections"


class AccountRole(StrEnum):
    CASH_AND_EQUIVALENTS = "cash_and_equivalents"
    DEFAULT_DEPOSIT = "default_deposit"
    RECEIVABLE = "receivable"
    PAYABLE = "payable"
    INVENTORY = "inventory"
    INVENTORY_PURCHASED = "inventory_purchased"
    INVENTORY_OPENING = "inventory_opening"
    LANDED_FREIGHT = "landed_freight"
    LANDED_INSURANCE = "landed_insurance"
    LANDED_DUTY = "landed_duty"
    LANDED_IMPORT_VAT = "landed_import_vat"
    TAX_INPUT = "tax_input"
    TAX_OUTPUT = "tax_output"
    TAX_WITHHELD_PAYABLE = "tax_withheld_payable"
    TAX_WITHHELD_CREDIT = "tax_withheld_credit"
    TAX_INPUT_PENDING = "tax_input_pending"
    TAX_OUTPUT_PENDING = "tax_output_pending"
    FIXED_ASSETS = "fixed_assets"
    INTANGIBLE_ASSETS = "intangible_assets"
    RETAINED_EARNINGS = "retained_earnings"
    SALES_REVENUE = "sales_revenue"
    STOCK_GAIN = "stock_gain"
    COGS = "cogs"
    GENERAL_EXPENSE = "general_expense"
    FX_GAIN = "fx_gain"
    FX_LOSS = "fx_loss"
    STOCK_SHRINKAGE = "stock_shrinkage"
    WORK_IN_PROGRESS = "work_in_progress"
    CONSIGNOR_PAYABLE = "consignor_payable"
    ONLINE_PAYMENT_FEES = "online_payment_fees"
    ACCUMULATED_DEPRECIATION = "accumulated_depreciation"
    DEPRECIATION_EXPENSE = "depreciation_expense"
    ASSETS_UNDER_CONSTRUCTION = "assets_under_construction"
    ASSET_DISPOSAL_CLEARING = "asset_disposal_clearing"
    DISPOSAL_GAIN = "disposal_gain"
    DISPOSAL_LOSS = "disposal_loss"
    IMPAIRMENT_LOSS = "impairment_loss"
    REVALUATION_SURPLUS = "revaluation_surplus"
    RESTRICTED_NET_ASSETS = "restricted_net_assets"
    DEFERRED_REVENUE = "deferred_revenue"
    DISPUTED_PAYMENTS = "disputed_payments"
    PAYMENT_DISPUTE_LOSSES = "payment_dispute_losses"
    SUSPENSE = "suspense"


R = AccountRole

ROLE_LABELS: dict[AccountRole, str] = {
    R.CASH_AND_EQUIVALENTS: "Cash and cash equivalents",
    R.DEFAULT_DEPOSIT: "Default deposit account",
    R.RECEIVABLE: "Accounts receivable",
    R.PAYABLE: "Accounts payable",
    R.INVENTORY: "Inventory",
    R.INVENTORY_PURCHASED: "Inventory purchased",
    R.INVENTORY_OPENING: "Opening inventory",
    R.LANDED_FREIGHT: "Freight clearing",
    R.LANDED_INSURANCE: "Insurance clearing",
    R.LANDED_DUTY: "Import duty clearing",
    R.LANDED_IMPORT_VAT: "Non-recoverable import VAT clearing",
    R.TAX_INPUT: "Input tax",
    R.TAX_OUTPUT: "Output tax",
    R.TAX_WITHHELD_PAYABLE: "Withheld tax payable",
    R.TAX_WITHHELD_CREDIT: "Withheld tax credit",
    R.TAX_INPUT_PENDING: "Input tax pending",
    R.TAX_OUTPUT_PENDING: "Output tax pending",
    R.FIXED_ASSETS: "Fixed assets",
    R.INTANGIBLE_ASSETS: "Intangible assets",
    R.RETAINED_EARNINGS: "Retained earnings",
    R.SALES_REVENUE: "Sales revenue",
    R.STOCK_GAIN: "Stock gains",
    R.COGS: "Cost of goods sold",
    R.GENERAL_EXPENSE: "General expenses",
    R.FX_GAIN: "Exchange gain",
    R.FX_LOSS: "Exchange loss",
    R.STOCK_SHRINKAGE: "Stock shrinkage and write-offs",
    R.WORK_IN_PROGRESS: "Work in progress",
    R.CONSIGNOR_PAYABLE: "Consignor payable",
    R.ONLINE_PAYMENT_FEES: "Online payment fees",
    R.ACCUMULATED_DEPRECIATION: "Accumulated depreciation",
    R.DEPRECIATION_EXPENSE: "Depreciation expense",
    R.ASSETS_UNDER_CONSTRUCTION: "Assets under construction",
    R.ASSET_DISPOSAL_CLEARING: "Asset sale clearing",
    R.DISPOSAL_GAIN: "Gain on disposal of assets",
    R.DISPOSAL_LOSS: "Loss on disposal of assets",
    R.IMPAIRMENT_LOSS: "Impairment of assets",
    R.REVALUATION_SURPLUS: "Revaluation surplus",
    R.RESTRICTED_NET_ASSETS: "Restricted net assets",
    R.DEFERRED_REVENUE: "Deferred revenue",
    R.DISPUTED_PAYMENTS: "Disputed payments",
    R.PAYMENT_DISPUTE_LOSSES: "Payment dispute losses",
    R.SUSPENSE: "Suspense",
}

_ASSET = frozenset({"asset"})
_REVENUE = frozenset({"revenue"})
_EXPENSE = frozenset({"expense"})

ROLE_TYPES: dict[AccountRole, frozenset[str]] = {
    R.CASH_AND_EQUIVALENTS: _ASSET,
    R.DEFAULT_DEPOSIT: _ASSET,
    R.RECEIVABLE: _ASSET,
    R.PAYABLE: frozenset({"liability"}),
    R.INVENTORY: _ASSET,
    R.INVENTORY_PURCHASED: _ASSET,
    R.INVENTORY_OPENING: _ASSET,
    R.LANDED_FREIGHT: _ASSET,
    R.LANDED_INSURANCE: _ASSET,
    R.LANDED_DUTY: _ASSET,
    R.LANDED_IMPORT_VAT: _ASSET,
    R.TAX_INPUT: _ASSET,
    R.TAX_OUTPUT: frozenset({"liability"}),
    R.TAX_WITHHELD_PAYABLE: frozenset({"liability"}),
    R.TAX_WITHHELD_CREDIT: _ASSET,
    R.TAX_INPUT_PENDING: _ASSET,
    R.TAX_OUTPUT_PENDING: frozenset({"liability"}),
    R.FIXED_ASSETS: _ASSET,
    R.INTANGIBLE_ASSETS: _ASSET,
    R.RETAINED_EARNINGS: frozenset({"equity"}),
    R.SALES_REVENUE: _REVENUE,
    R.STOCK_GAIN: _REVENUE,
    R.COGS: frozenset({"cogs"}),
    R.GENERAL_EXPENSE: _EXPENSE,
    R.FX_GAIN: _REVENUE,
    R.FX_LOSS: _EXPENSE,
    R.STOCK_SHRINKAGE: _EXPENSE,
    R.WORK_IN_PROGRESS: _ASSET,
    R.CONSIGNOR_PAYABLE: frozenset({"liability"}),
    R.ONLINE_PAYMENT_FEES: _EXPENSE,
    # A contra asset: it holds a credit balance against the cost on the asset accounts.
    R.ACCUMULATED_DEPRECIATION: _ASSET,
    R.DEPRECIATION_EXPENSE: _EXPENSE,
    R.ASSETS_UNDER_CONSTRUCTION: _ASSET,
    R.ASSET_DISPOSAL_CLEARING: _ASSET,
    R.DISPOSAL_GAIN: _REVENUE,
    R.DISPOSAL_LOSS: _EXPENSE,
    R.IMPAIRMENT_LOSS: _EXPENSE,
    R.REVALUATION_SURPLUS: frozenset({"equity"}),
    R.RESTRICTED_NET_ASSETS: frozenset({"equity"}),
    R.DEFERRED_REVENUE: frozenset({"liability"}),
    R.DISPUTED_PAYMENTS: _ASSET,
    R.PAYMENT_DISPUTE_LOSSES: _EXPENSE,
    R.SUSPENSE: _ASSET,
}

# Roles a posting lands on directly, so the target must be a concrete account,
# not a header other accounts roll up into. Cash and inventory only group the
# accounts under them; every other role receives debits and credits.
POSTABLE_ROLES: frozenset[AccountRole] = frozenset(R) - {R.CASH_AND_EQUIVALENTS, R.INVENTORY}

# The targets of a seeded chart. A company created by this release starts with
# these, and the upgrade maps an existing company to them only where the account
# exists with a compatible type. They are never a posting fallback.
SEEDED_TARGETS: dict[AccountRole, str] = {
    R.CASH_AND_EQUIVALENTS: "1110",
    R.DEFAULT_DEPOSIT: "1111",
    R.RECEIVABLE: "1120",
    R.PAYABLE: "2110",
    R.INVENTORY: "1130",
    R.INVENTORY_PURCHASED: "1130-P",
    R.INVENTORY_OPENING: "1130-OB",
    R.LANDED_FREIGHT: "1130-FRT",
    R.LANDED_INSURANCE: "1130-INS",
    R.LANDED_DUTY: "1130-DTY",
    R.LANDED_IMPORT_VAT: "1130-IVT",
    R.TAX_INPUT: "1150",
    R.TAX_OUTPUT: "2120",
    R.TAX_WITHHELD_PAYABLE: "2130",
    R.FIXED_ASSETS: "1210",
    R.INTANGIBLE_ASSETS: "1230",
    R.RETAINED_EARNINGS: "3200",
    R.SALES_REVENUE: "4100",
    R.STOCK_GAIN: "4300",
    R.COGS: "5100",
    R.GENERAL_EXPENSE: "6950",
    R.FX_GAIN: "6960",
    R.FX_LOSS: "6960",
    R.STOCK_SHRINKAGE: "6970",
    R.WORK_IN_PROGRESS: "1130-WIP",
    R.CONSIGNOR_PAYABLE: "2115",
    R.ONLINE_PAYMENT_FEES: "6940",
    R.ACCUMULATED_DEPRECIATION: "1220",
    R.DEPRECIATION_EXPENSE: "6400",
    R.ASSETS_UNDER_CONSTRUCTION: "1240",
    R.ASSET_DISPOSAL_CLEARING: "1160",
    R.DISPOSAL_GAIN: "6980",
    R.DISPOSAL_LOSS: "6980",
    R.IMPAIRMENT_LOSS: "6410",
    R.REVALUATION_SURPLUS: "3400",
    R.DEFERRED_REVENUE: "2160",
    R.DISPUTED_PAYMENTS: "1170",
    R.PAYMENT_DISPUTE_LOSSES: "6945",
}

# Roles a seeded chart holds no account for: Celerp adds this account (code, name, account
# type, parent) and maps the role to it when the feature posting there is first used
# (account_roles.map_added_role), never before.
ADDED_WHEN_TURNED_ON: dict[AccountRole, tuple[str, str, str, str]] = {
    R.RESTRICTED_NET_ASSETS: ("3500", "Restricted Net Assets", "equity", "3000"),
    R.SUSPENSE: ("1190", "Suspense", "asset", "1100"),
    R.TAX_WITHHELD_CREDIT: ("1180", "Withheld Tax Credit", "asset", "1100"),
    R.TAX_INPUT_PENDING: ("1155", "Input Tax Pending", "asset", "1100"),
    R.TAX_OUTPUT_PENDING: ("2125", "Output Tax Pending", "liability", "2100"),
}

# The default code of every role: the seeded account, or the one added when turned on.
DEFAULT_CODES: dict[AccountRole, str] = {
    **SEEDED_TARGETS, **{role: account[0] for role, account in ADDED_WHEN_TURNED_ON.items()}}


def chart_from_elsewhere(settings: dict) -> bool:
    """Whether the company's chart came from outside Celerp (a migration's source books or a
    restored backup), so an account carrying a default number proves nothing about it."""
    return SOURCE_CONTROLS_KEY in settings or bool(settings.get("restored_backup"))


# Landed-cost clearing role per landed-cost kind, and back.
LANDED_ROLE_BY_KIND: dict[str, AccountRole] = {
    "freight": R.LANDED_FREIGHT,
    "insurance": R.LANDED_INSURANCE,
    "duty": R.LANDED_DUTY,
    "import_vat": R.LANDED_IMPORT_VAT,
}
LANDED_KIND_BY_ROLE: dict[str, str] = {role.value: kind for kind, role in LANDED_ROLE_BY_KIND.items()}

# Roles whose accounts hold the value of goods on hand: stock itself, its opening
# balance, and landed cost waiting to be capitalized into it. Work in progress is not
# one of them: it carries material issued to a production run, which is no longer a
# lot on hand, and is checked against the open runs instead.
INVENTORY_VALUE_ROLES: frozenset[AccountRole] = frozenset({
    R.INVENTORY, R.INVENTORY_PURCHASED, R.INVENTORY_OPENING, *LANDED_ROLE_BY_KIND.values()})

# Roles whose recognized balance keeps moving on the account it was recognized on, after
# a remap (account_roles.continue_role): such an account stays usable while it holds one.
CONTINUED_ROLES: tuple[AccountRole, ...] = (R.WORK_IN_PROGRESS, R.INVENTORY_OPENING)

# Roles grouped by the workflow that needs them, for migration readiness and the
# Settings panel. A group's roles only block finalization when the company uses it.
ROLE_GROUPS: dict[str, tuple[AccountRole, ...]] = {
    "core": (R.RECEIVABLE, R.PAYABLE, R.SALES_REVENUE, R.GENERAL_EXPENSE, R.DEFAULT_DEPOSIT,
             R.RETAINED_EARNINGS, R.CASH_AND_EQUIVALENTS),
    "tax": (R.TAX_INPUT, R.TAX_OUTPUT),
    "withholding": (R.TAX_WITHHELD_PAYABLE,),
    "sales_withholding": (R.TAX_WITHHELD_CREDIT,),
    "cash_basis": (R.TAX_INPUT_PENDING, R.TAX_OUTPUT_PENDING),
    "inventory": (R.INVENTORY, R.INVENTORY_PURCHASED, R.INVENTORY_OPENING, R.COGS,
                  R.STOCK_GAIN, R.STOCK_SHRINKAGE),
    "landed_cost": (R.LANDED_FREIGHT, R.LANDED_INSURANCE, R.LANDED_DUTY, R.LANDED_IMPORT_VAT),
    "fx": (R.FX_GAIN, R.FX_LOSS),
    "fixed_assets": (R.FIXED_ASSETS, R.INTANGIBLE_ASSETS, R.ACCUMULATED_DEPRECIATION, R.DEPRECIATION_EXPENSE,
                     R.ASSETS_UNDER_CONSTRUCTION, R.ASSET_DISPOSAL_CLEARING, R.DISPOSAL_GAIN,
                     R.DISPOSAL_LOSS, R.IMPAIRMENT_LOSS, R.REVALUATION_SURPLUS),
    "manufacturing": (R.WORK_IN_PROGRESS,),
    "consignment": (R.CONSIGNOR_PAYABLE,),
    "online_payments": (R.ONLINE_PAYMENT_FEES, R.DISPUTED_PAYMENTS, R.PAYMENT_DISPUTE_LOSSES),
    "funds": (R.RESTRICTED_NET_ASSETS,),
    "recognition": (R.DEFERRED_REVENUE,),
    "bank": (R.SUSPENSE,),
}

# Roles whose accounts hold stock or its cost. Stock is always unrestricted: a journal
# line on one of them never carries a restricted fund (journal_accounts.check_fund_rules).
STOCK_ROLES: tuple[AccountRole, ...] = (
    R.INVENTORY, R.INVENTORY_PURCHASED, R.INVENTORY_OPENING, R.COGS, R.WORK_IN_PROGRESS,
    R.LANDED_FREIGHT, R.LANDED_INSURANCE, R.LANDED_DUTY, R.LANDED_IMPORT_VAT, R.CONSIGNOR_PAYABLE)

# Roles a company whose chart came from elsewhere (a migration or a restored backup)
# never has mapped by default code: its chart predates the role, so an account that
# happens to carry the default number proves nothing about what it holds.
UNGUESSED_ROLES: frozenset[AccountRole] = frozenset({
    R.INTANGIBLE_ASSETS, R.WORK_IN_PROGRESS, R.CONSIGNOR_PAYABLE, R.ACCUMULATED_DEPRECIATION, R.DEPRECIATION_EXPENSE,
    R.ASSETS_UNDER_CONSTRUCTION, R.ASSET_DISPOSAL_CLEARING, R.DISPOSAL_GAIN, R.DISPOSAL_LOSS,
    R.IMPAIRMENT_LOSS, R.REVALUATION_SURPLUS, R.ONLINE_PAYMENT_FEES,
    R.DEFERRED_REVENUE, R.DISPUTED_PAYMENTS, R.PAYMENT_DISPUTE_LOSSES})

# Gain and loss pairs that may share one net account (then of either type) or be split
# (gain revenue, loss expense).
SHARED_PAIRS: tuple[tuple[AccountRole, AccountRole], ...] = (
    (R.FX_GAIN, R.FX_LOSS), (R.DISPOSAL_GAIN, R.DISPOSAL_LOSS))


def pair_of(role: str) -> tuple[AccountRole, AccountRole] | None:
    """The gain and loss pair ``role`` belongs to, if any."""
    return next((pair for pair in SHARED_PAIRS if role in pair), None)


def is_role(value: object) -> bool:
    return isinstance(value, str) and value in AccountRole._value2member_map_


def allowed_types(role: str, role_map: dict[str, str]) -> frozenset[str]:
    """Account types a target of ``role`` may have under ``role_map``.

    Exchange gain and loss, and disposal gain and loss, either share one net account,
    which may then be revenue or expense, or are split, when gain must be revenue and
    loss expense.
    """
    role = AccountRole(role)
    pair = pair_of(role)
    if pair:
        gain, loss = role_map.get(pair[0].value), role_map.get(pair[1].value)
        if gain and gain == loss:
            return _REVENUE | _EXPENSE
    return ROLE_TYPES[role]


def account_label(account: Mapping | None) -> str:
    """An account as users read it: code and name, the name alone when an importer made
    the code up (its stored code_generated flag), the code alone when there is no name."""
    account = account or {}
    code, name = account.get("code"), account.get("name")
    if code and name:
        return name if account.get("code_generated") else f"{code} {name}"
    return code or name or ""


_OPEN_DOCUMENT = ("/docs/{doc_id}", "compliance.open_document", "edit_documents")
# A refusal resolved on one page: its key -> (that page, formatted with the refusal's params;
# the catalog key naming the page; the permission the page needs to take the step).
REFUSAL_FIXES = {
    "error.period_locked": (PERIOD_LOCK_PATH, "page.period_lock", "manage_accounting"),
    "mfg.period_locked": (PERIOD_LOCK_PATH, "page.period_lock", "manage_accounting"),
    "error.recon_entry_held": ("/accounting/reconcile/bank/{bank_id}?view=posted", "recon.view_completed",
                               "manage_accounting"),
    "error.recon_period_changed": ("/accounting/reconcile/bank/{bank_id}?view=posted", "recon.view_completed",
                                   "manage_accounting"),
    "tax.withholding_correction_first": (WITHHOLDING_CORRECTIONS_PATH, "page.withholding_corrections",
                                         "manage_accounting"),
    "reconciliation.no_client_user": ("/settings/general?tab=users", "settings.tab_users", "manage_company_settings"),
    **{f"exchange.err_{reason}": _OPEN_DOCUMENT
       for reason in ("out_of_scope_mixed", "line_taxes", "shipping_taxes", "line_rate", "shipping_rate",
                      "group_tax_rounding", "unexportable", "no_customer", "no_buyer_country", "no_number", "no_issue_date")},
    "exchange.err_no_seller": ("/settings/general?tab=company", "settings.tab_company", "manage_company_settings"),
    "exchange.err_no_seller_country": ("/finance/company-details", "settings.company_details",
                                       "manage_company_settings"),
    "localization.err_calendar_unknown": ("/settings/sales?tab=numbering", "settings_sales.tab_numbering",
                                          "manage_company_settings"),
    **{f"compliance.issue_{reason}": fix for reasons, fix in (
        (("obligation", "serializer", "not_checked", "transport"), ("/modules", "nav.modules", "manage_company_settings")),
        (("permit", "startup_check", "branch_missing"),
         (compliance.SETTINGS_PATH, "page.tax_compliance", "manage_company_settings")),
        (("not_approved", "approved_version", "approved_package", "authorization"),
         (compliance.APPROVAL_PATH, "page.tax_compliance_approval", "manage_company_settings")),
        (("credential",), (compliance.CREDENTIALS_PATH, "page.tax_compliance_credentials", "manage_company_settings")),
        (("snapshot", "legal_fields"), _OPEN_DOCUMENT),
    ) for reason in reasons},
    "item.attribute_not_in_category": ("/settings/inventory?tab=categories", "settings.tab_categories",
                                       "manage_company_settings"),
}
# The settings of the company the current request acts in (get_auth_context): who holds a
# fix page's permission there. Outside a request the registry's default grants answer.
REQUEST_COMPANY_SETTINGS: ContextVar[dict | None] = ContextVar("request_company_settings", default=None)


def refusal_fix(key: str, params: dict) -> dict | None:
    """The way out of the refusal ``key``: the page that resolves it and the roles that may
    take the step there in the request's company, so each reader sees the link when their
    role may use it and who to ask when it may not (ui.components.shell.refusal_fix)."""
    fix = REFUSAL_FIXES.get(key)
    if fix is None:
        return None
    from celerp.services.permissions import ROLES, resolved_grant_roles

    granted = resolved_grant_roles(REQUEST_COMPANY_SETTINGS.get(), fix[2])
    return {"href": fix[0].format(**params), "label_key": fix[1],
            "roles": [r.key for r in reversed(ROLES) if r.key in granted]}


def refusal(key: str, message: str, /, **params) -> dict:
    """A message the UI can show in the user's language: ``message`` is the English text,
    ``message_key`` and ``params`` let a translation say the same thing (ui.i18n.refusal_text).
    A ``role`` param is shown as that posting role's label, ``type`` and ``types`` as
    account types; a date travels as its ISO day and is shown as a date in the reader's language;
    an amount travels as its exact digits, so the refusal is always a JSON body. A refusal one
    page resolves carries its ``fix`` (refusal_fix)."""
    params = {name: value.isoformat() if isinstance(value, date) else str(value) if isinstance(value, Decimal)
              else value for name, value in params.items()}
    out = {"message": message, "message_key": key, "params": params}
    fix = refusal_fix(key, params)
    return {**out, "fix": fix} if fix else out


def catalog_refusal(key: str, /, **params) -> dict:
    """The ``refusal`` whose English is the en catalog's text for ``key``, its params read
    as refusal_text reads them (a nested refusal as its own text)."""
    from ui.i18n import english, refusal_text  # ui.i18n reads prices, whose cost rules raise Refused

    with english():
        message = refusal_text(refusal(key, "", **params))
    return refusal(key, message, **params)


def refused(status: int, key: str, /, **params) -> HTTPException:
    """The refusal ``key`` of the catalog with the way on: ``href`` and ``action`` (the link's
    label key), or ``links`` (each {"label", "href"}), which the page shows beside the message."""
    return HTTPException(status_code=status, detail=catalog_refusal(key, **params))


def period_locked_refusal(lock_date: str | date) -> dict:
    """A date at or before the lock date refused, naming who can move the lock and where."""
    return catalog_refusal("error.period_locked", date=lock_date,
                           permission=catalog_refusal("perm.name.manage_accounting"),
                           place=catalog_refusal("page.period_lock"))


class KeyedRefusal(Exception):
    """A refusal raised where it is met: ``detail`` is the ``refusal`` a route answers
    with, so it reads in each reader's language; its text is the refusal in the language
    of the request that met it. ``message`` is the English, the en catalog's when not given.
    Refused is the one most code raises; a refusal an app exception handler answers with,
    which no ``except ValueError`` on its way may catch, derives from this directly."""

    def __init__(self, key: str, message: str | None = None, /, **params):
        from ui.i18n import refusal_text  # ui.i18n reads prices, whose cost rules raise this

        self.detail = catalog_refusal(key, **params) if message is None else refusal(key, message, **params)
        super().__init__(refusal_text(self.detail))

    @classmethod
    def of(cls, detail: dict):
        """The refusal ``detail`` (a ``refusal``) raised as this class."""
        return cls(detail["message_key"], detail["message"], **detail["params"])


class Refused(KeyedRefusal, ValueError):
    """A keyed refusal that is also a ValueError, so a validator's caller that refuses
    a ValueError refuses this one too."""


def refusal_detail(exc: Exception):
    """The detail a route answers a caught exception with: its own ``detail`` when it has
    one, so a keyed refusal keeps its key, else its text: a t() text raised as its one
    argument is answered as raised, so it keeps its key (str() writes it as plain text)."""
    from ui.i18n import Text  # ui.i18n reads prices, whose cost rules raise a refusal

    if hasattr(exc, "detail"):
        return exc.detail
    return exc.args[0] if len(exc.args) == 1 and isinstance(exc.args[0], Text) else str(exc)


def named_refusal(exc: Exception) -> dict | None:
    """The keyed refusal with a way out (``fix``) that ``exc`` carries, else None: a condition
    the person can clear (a period lock over the date, an account to set up). A place that
    answers refusals with its own code passes this one through, so the person reads the real
    reason and its way out; only an unnamed refusal falls back to that place's own code."""
    detail = refusal_detail(exc)
    return detail if isinstance(detail, dict) and detail.get("message_key") and detail.get("fix") else None


@contextmanager
def refusals_as(listed: type[KeyedRefusal]):
    """A refusal raised inside becomes ``listed`` with its key (an unkeyed one under the
    generic key, as written), so a sync lists it as a line each reader reads in their own
    language instead of failing."""
    from fastapi import HTTPException

    from celerp.error_body import as_refusal, as_written

    try:
        yield
    except (HTTPException, Refused) as exc:
        detail = as_refusal(refusal_detail(exc))
        if not (isinstance(detail, dict) and detail.get("message_key")):
            detail = as_written(detail)
        raise listed.of(detail) from exc


def field_refusal(field: str, text) -> dict:
    """The refusal of one form ``field``: ``text`` (a t() text or a ``refusal``) as the
    refusal it reads as, plain text under the generic key, naming the field. A form refused
    field by field answers a list of them under ``errors``."""
    from celerp.error_body import as_refusal, as_written, keyed

    refused = as_refusal(text)
    return {**(refused if keyed(refused) else as_written(refused)), "field": field}


def no_account_chosen() -> dict:
    """The refusal for setting a posting account with none chosen."""
    return refusal("posting.choose_account", "Choose an account.")


def needs_accounting() -> dict:
    """The refusal for setting a posting account while the accounting module is off."""
    return refusal("posting.needs_accounting", "Posting accounts need the accounting module.")


def unknown_role(role) -> dict:
    """The refusal for a posting role that does not exist."""
    return refusal("posting.unknown_role_named", f"Unknown posting role: {role}.", name=str(role))


def type_list(types) -> str:
    return " or ".join(sorted(types))


def target_problem(role: str, role_map: dict[str, str], account: dict | None) -> dict | None:
    """Why ``account`` cannot take new recognition for ``role`` (a ``refusal``), or None
    when it can.

    ``account`` is the chart row as {"code", "account_type", "is_active",
    "has_children", "foreign_bank"}, or None when the company has no such account. A role
    other than the cash roles never takes a bank account kept in another currency than the
    books' (``foreign_bank``): its automatic postings carry books-currency amounts only, so
    the journal boundary would refuse each one with nothing the writer's form could change."""
    code = role_map.get(str(role))
    role = AccountRole(role)
    label = ROLE_LABELS[role]
    if account is None:
        return refusal("posting.problem.not_in_chart",
                       f"{label} is set to account {code}, which is not in the chart of accounts.",
                       role=role.value, code=code)
    code = account["code"]
    if not account.get("is_active", True):
        return refusal("posting.problem.inactive", f"{label} is set to account {code}, which is inactive.",
                       role=role.value, code=code)
    types = allowed_types(role, role_map)
    if account.get("account_type") not in types:
        return refusal("posting.problem.wrong_type",
                       f"{label} is set to account {code}, of type {account.get('account_type')}; "
                       f"it must be of type {type_list(types)}.",
                       role=role.value, code=code, type=account.get("account_type"), types=sorted(types))
    if account.get("foreign_bank") and role not in (R.CASH_AND_EQUIVALENTS, R.DEFAULT_DEPOSIT):
        from celerp.services.journal_accounts import destination_refusal

        return destination_refusal("foreign_bank", code, account, role=role.value)
    if role in POSTABLE_ROLES and account.get("has_children"):
        return refusal("posting.problem.header",
                       f"{label} is set to account {code}, a header account; choose an account under it.",
                       role=role.value, code=code)
    return None
