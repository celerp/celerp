# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

from __future__ import annotations

import asyncio
import copy
import logging
import math
import re
import uuid
from datetime import date

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import PlainTextResponse
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, JsonValue, field_validator, model_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from celerp.accounting_roles import Refused, catalog_refusal, refusal_detail, refused
from celerp.db import get_session, sqlstate
from celerp.events.engine import emit_event
from celerp.importers.results import BatchImportResult, record_refused, row_flag, row_n, row_refusal
from celerp.localization import COUNTRY_CODE
from celerp.localization.apply import refuse_removing_used_codes
from celerp.localization.identity import checked_rows, identity_messages, refuse_stale
from celerp.localization.language import require_document_language
from celerp.localization.subdivision import check_subdivision, line_tax_component
from celerp.localization.taxcodes import TaxCategory, TaxCode, TaxListRefused, TaxVersion, list_fingerprint
from celerp.models.company import Company, Location, User
from celerp.models.accounting import UserCompany
from celerp.agent_markers import agent_excluded, agent_gate
from celerp.services.auth import (
    AuthContext,
    first_usable_company_link,
    get_auth_context,
    get_current_company_id,
    get_current_user,
    get_current_role,
    hash_password,
    require_install_owner,
    MIN_PASSWORD_LENGTH,
    normalize_role,
    ROLE_LEVELS,
    validate_password,
)
from celerp.services.permissions import (
    PERMISSIONS,
    ROLES,
    get_current_company_settings,
    locked_authority,
    require_permission,
    resolved_grant_roles,
    role_has_permission,
)
from celerp.schemas.numbers import FiniteFloat
from celerp.tax_regimes import (
    TAX_TYPES, configured, country_refusal, purchasing_taxes, sales_taxes, tax_country, tax_name_key,
    with_taxes,
)
from celerp.services import company_lifecycle, nav_overrides
from celerp.services.currencies import CURRENCY_CODES, require_phone
from celerp.services.locations import make_default_location
from celerp.services.provisioning import provision_additional_company
from celerp.services.terms import terms_templates
from celerp.services.payment_terms import DEFAULT_PAYMENT_TERMS, company_payment_terms
from celerp.services.account_roles import current_settings, map_tax_roles
from celerp.services.business_time import business_timezone
from celerp.services.company_settings import BOOKS_KEYS, record_change, require_general
from celerp.services.attachments import company_file_name, read_company_file, storing, upload_body, uploaded_form
from celerp.services.company_logo import MAX_LOGO_BYTES, delete_logo_file, logo_mime
from celerp.services.company_lock import lock_company, lock_company_for_deletion, locked_company
from celerp.services.journal_accounts import CATEGORY_INCOME_ACCOUNTS, CHART_MODULE, lock_accounts, require_income_account
from celerp.services.recognition import GIFT_CATEGORIES
from celerp.services.tax_seed_notice import reconcile_tax_seed_notices
from ui.components.encode import inert_media_type
from ui.i18n import t

router = APIRouter(dependencies=[Depends(get_current_user)])

logger = logging.getLogger(__name__)

async def _books_currency_set(session: AsyncSession, company_id) -> None:
    """Tell every module the books' currency was just set, so what it keeps in the
    books' currency (the default bank account) follows."""
    from celerp.modules.slots import fire_lifecycle
    await session.flush()
    await fire_lifecycle("on_books_currency_set", session=session, company_id=company_id)


class CompanyPatch(BaseModel):
    name: str | None = None
    settings: dict = Field(default_factory=dict)


class RolePermissionPatch(BaseModel):
    perm_key: str
    role_key: str
    granted: bool


class NavOverridesPatch(BaseModel):
    """The whole of the company's side-menu choices; what is not listed is shown in its default place."""
    hidden_entries: list[str] = Field(default_factory=list, description="Menu entries to hide, by stable key or href.")
    hidden_groups: list[str] = Field(default_factory=list, description="Menu groups to hide, by stable group key.")
    entry_order: list[str] = Field(default_factory=list, description="Entries in the order they are shown within their group.")
    group_order: list[str] = Field(default_factory=list, description="Groups in the order they are shown.")


class LocationCreate(BaseModel):
    name: str
    type: str
    address: dict | None = None
    is_default: bool = False


class LocationPatch(BaseModel):
    name: str | None = None
    address: dict | None = None
    type: str | None = None
    is_default: bool | None = None


class UserCreate(BaseModel):
    email: str
    name: str
    role: str = "user"
    password: str


class UserPatch(BaseModel):
    # Only the per-company membership is editable here: role and active flag.
    # name and password live on the global User row shared across every company
    # the user belongs to, so a single company's admin must never overwrite them
    # through a membership patch. extra="forbid" rejects those (and any unknown)
    # fields with a 422 rather than silently ignoring them.
    model_config = {"extra": "forbid"}

    role: str | None = None
    is_active: bool | None = None


class ItemSchemaField(BaseModel):
    key: str
    label: str
    type: str  # text|number|money|select|date|boolean|weight|status|image
    editable: bool = True
    required: bool = False
    options: list[str] = Field(default_factory=list)
    visible_to_roles: list[str] = Field(default_factory=list)  # empty = all roles
    position: FiniteFloat = 0
    show_in_table: bool = True  # False = hidden in list view by default


class ItemSchemaPatch(BaseModel):
    fields: list[ItemSchemaField]


class CategorySchemaPatch(BaseModel):
    fields: list[ItemSchemaField]

    @model_validator(mode="after")
    def _unique_keys(self) -> "CategorySchemaPatch":
        keys = [f.key for f in self.fields]
        seen: set[str] = set()
        dupes = [k for k in keys if k in seen or seen.add(k)]  # type: ignore[func-returns-value]
        if dupes:
            raise ValueError(f"Duplicate field keys: {', '.join(sorted(set(dupes)))}")
        return self


# A column key is free text (a category attribute's key, an imported header): any printable
# character, Thai or a symbol included, up to 100 (the length of an imported header); a control
# character (C0, DEL, C1) is refused (GEN-084).
_ColumnKey = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f-\x9f]+$")]


class ColumnLayout(BaseModel):
    """One table's column setup: which columns show, their order, and their widths (a CSS
    width or a percentage of the table)."""
    model_config = ConfigDict(extra="forbid")
    vis: dict[_ColumnKey, bool] | None = Field(default=None, max_length=200)
    order: list[_ColumnKey] | None = Field(default=None, max_length=200)
    widths: dict[_ColumnKey, Annotated[str, Field(max_length=20)] | FiniteFloat] | None = Field(default=None, max_length=200)


# The tables that have a column setup: the item list, the two contact lists, the documents,
# lists and payments pages (one setup each, whatever the type shown), and the lines of each kind
# of document or list (doc_lines_<kind>). One user keeps at most MAX_COLUMN_TABLES.
COLUMN_TABLES = frozenset({"inventory", "customers", "vendors", "docs", "lists", "payments"})
_DOC_LINES_TABLE = re.compile(r"doc_lines_[a-z][a-z_]{0,60}")
MAX_COLUMN_TABLES = 40


class ColumnPrefsPatch(BaseModel):
    # key = table name; a layout's given parts replace the saved ones, null forgets the table
    prefs: dict[_ColumnKey, ColumnLayout | None] = Field(max_length=50)
    # Moving an older copy (a browser's own, from before the setup lived on the server): a part
    # the user has saved is kept and only the parts they lack are filled.
    keep_saved: bool = False


class TaxRatesPatch(BaseModel):
    """A whole tax list and the list_fingerprint of the list it was edited from."""
    taxes: list[TaxCode]
    fingerprint: str


def _unique_tax_names(taxes: list) -> list:
    """No two taxes of one pack share a name, as tax_name_key compares them."""
    seen: set[str] = set()
    for tax in taxes:
        key = tax_name_key(tax.name)
        if key in seen:
            raise ValueError(f"duplicate tax name {tax.name.strip()!r}")
        seen.add(key)
    return taxes


def _named(name: str) -> str:
    if not tax_name_key(name):
        raise ValueError("a name is required")
    return name


def _known_currency(code: str) -> str:
    if code not in CURRENCY_CODES:
        raise ValueError(f"{code!r} is not a known currency code")
    return code


PackName = Annotated[str, AfterValidator(_named)]
PackCurrency = Annotated[str, AfterValidator(_known_currency)]
PACK_ID = r"^[a-z0-9][a-z0-9-]*$"


def _iso_day(value):
    if not (isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)):
        raise ValueError("a day is written as text, YYYY-MM-DD")
    return date.fromisoformat(value)


PackDate = Annotated[date, BeforeValidator(_iso_day)]


class _PackPart(BaseModel):
    """A part of a country pack file. A pack writes only what it means: an unknown field, a value
    of another type (no coercion) and a field written as null are refused, so every value that
    passes means what its reader takes it to mean. A field left out takes its default; for a
    retired row's match fields, left out means not compared."""
    model_config = ConfigDict(extra="forbid", strict=True)

    @model_validator(mode="before")
    @classmethod
    def _no_nulls(cls, data):
        if isinstance(data, dict) and (nulls := sorted(str(k) for k, v in data.items() if v is None)):
            raise ValueError(f"{', '.join(nulls)} written as null (leave a field out instead)")
        return data


class PackTaxVersion(_PackPart, TaxVersion):
    """A dated rate of a pack's tax code, the TaxVersion fields written as numbers and ISO dates."""
    valid_from: PackDate | None = None
    valid_to: PackDate | None = None


class PackTaxCode(_PackPart, TaxCode):
    """One tax code of a country pack: a TaxCode whose ``id`` and ``category`` the pack always writes,
    so a company seeded from it knows what each code means and keeps its id across updates."""
    id: str = Field(pattern=PACK_ID)
    name: PackName
    category: TaxCategory
    versions: list[PackTaxVersion] = Field(min_length=1)


class RetiredTaxRow(_PackPart):
    """A row a retired entry matches: its name, as tax_name_key compares it, and each other field
    given. ``rate`` is written as a positive rate, its direction given by ``category``."""
    name: PackName
    rate: FiniteFloat | None = None
    category: TaxCategory | None = None
    is_default: bool | None = None
    is_compound: bool | None = None

    @field_validator("rate")
    @classmethod
    def _not_negative(cls, rate: float | None) -> float | None:
        if rate is not None and rate < 0:
            raise ValueError(f"rate {rate:g} is negative (a withheld tax is written with category withholding)")
        return rate


class RetiredTax(_PackPart):
    """Rows an earlier release seeded that are no longer right, as a country pack lists them. A
    company still holding them is told (services/tax_seed_notice.py), never changed. ``match`` is
    "all" when a list must hold every row, "any" when one is enough; with ``currency`` given, only
    a company whose books are in that currency holds the retired rows."""
    id: str = Field(pattern=PACK_ID)
    match: Literal["all", "any"]
    currency: PackCurrency | None = None
    rows: list[RetiredTaxRow] = Field(min_length=1)


class PackCompanyDefaults(_PackPart):
    currency: PackCurrency


class ItemRate(_PackPart):
    """Items whose HS code starts with ``hs_prefix`` take the code ``code_id`` from ``valid_from``;
    the longest matching prefix wins."""
    hs_prefix: str = Field(pattern=r"^[0-9]{2,8}$")
    code_id: str
    valid_from: PackDate


class CashBasisCutoff(_PackPart):
    """The last day cash-basis tax may stay unpaid: ``month`` and ``day`` of the year
    ``years_after`` the document's year (Spain: 31 December of the following year is 12, 31, 1)."""
    month: int = Field(ge=1, le=12)
    day: int = Field(ge=1, le=31)
    years_after: int = Field(ge=0)


class IdentityScheme(_PackPart):
    """A kind of tax number a company or contact of the country holds."""
    scheme: str = Field(pattern=PACK_ID)
    label: str
    default: bool = False


class Subdivision(_PackPart):
    """A state, province or region of the country."""
    code: str = Field(min_length=1)
    name: PackName


class SubdivisionWhen(_PackPart):
    """What a subdivision rule tests, exactly one of: the buyer in another subdivision than the
    seller (both known), or the buyer in one of the listed codes."""
    buyer_subdivision_differs: bool | None = None
    subdivision_in: list[str] | None = None

    @model_validator(mode="after")
    def _one_condition(self) -> "SubdivisionWhen":
        if len(self.model_fields_set) != 1:
            raise ValueError("when takes exactly one of buyer_subdivision_differs, subdivision_in")
        return self


class SubdivisionRule(_PackPart):
    """A rule a new line's default tax follows: when its condition holds, the line takes the tax
    component it names, as the place of supply (``prefer_component``) or the territory with its
    own tax (``territory``) sets it. Exactly one of the two."""
    when: SubdivisionWhen
    prefer_component: str | None = None
    territory: str | None = None

    @model_validator(mode="after")
    def _one_action(self) -> "SubdivisionRule":
        if len(self.model_fields_set - {"when"}) != 1:
            raise ValueError("a rule names exactly one of prefer_component, territory")
        return self

    @property
    def component(self) -> str:
        return self.prefer_component or self.territory or ""


# The keys of a pack's legal block.
LEGAL_KEYS = ("title", "required", "strings", "hs_code")


class CountryPack(_PackPart):
    """A country pack file (scripts/l10n_packs.py validates each one with it before locking it).
    ``version`` is a tag word, letters and digits joined by dots or hyphens, as fetch names the
    pack's release ``v<version>``. ``fields`` and ``legal`` are pack data the compliance modules read."""
    format: Literal["celerp-localization"]
    schema_version: Literal[2]
    country: str = Field(pattern=f"^{COUNTRY_CODE}$")
    version: str = Field(pattern=r"^[A-Za-z0-9]+([.-][A-Za-z0-9]+)*$")
    company_defaults: PackCompanyDefaults
    taxes: list[PackTaxCode]
    retired: list[RetiredTax] = []
    item_rate_table: list[ItemRate] = []
    cash_basis_cutoff: CashBasisCutoff | None = None
    identity_schemes: list[IdentityScheme] = []
    subdivisions: list[Subdivision] = []
    subdivision_rules: list[SubdivisionRule] = []
    fields: dict[Literal["item", "contact", "document"], list[dict[str, JsonValue]]] = {}
    legal: dict[str, JsonValue] = {}

    _names_unique = field_validator("taxes")(_unique_tax_names)

    @field_validator("taxes")
    @classmethod
    def _tax_ids_unique(cls, taxes: list[PackTaxCode]) -> list[PackTaxCode]:
        _refuse_duplicates("tax id", [tax.id for tax in taxes])
        return taxes

    @field_validator("retired")
    @classmethod
    def _ids_unique(cls, retired: list[RetiredTax]) -> list[RetiredTax]:
        _refuse_duplicates("retired id", [entry.id for entry in retired])
        return retired

    @model_validator(mode="after")
    def _cross_field(self) -> "CountryPack":
        cash = sorted(tax.name for tax in self.taxes if tax.cash_basis)
        if cash and self.cash_basis_cutoff is None:
            raise ValueError(f"cash_basis_cutoff is required: {', '.join(cash)} is cash basis")
        ids, seen = {tax.id for tax in self.taxes}, set()
        for i, row in enumerate(self.item_rate_table):
            if row.code_id not in ids:
                raise ValueError(f"item_rate_table row {i}: code_id {row.code_id!r} is not a tax id of this pack")
            if (row.hs_prefix, row.valid_from) in seen:
                raise ValueError(f"item_rate_table row {i}: prefix {row.hs_prefix} from {row.valid_from} is listed twice")
            seen.add((row.hs_prefix, row.valid_from))
        self._compliance_blocks()
        return self

    def _compliance_blocks(self) -> None:
        """The identity, subdivision, field and legal blocks: one default scheme when any is
        listed, subdivision codes prefixed by the country and listed once, rules naming listed
        codes and known components, field keys once per entity, known legal keys."""
        if self.identity_schemes and sum(1 for s in self.identity_schemes if s.default) != 1:
            raise ValueError("identity_schemes: exactly one scheme is the default")
        _refuse_duplicates("identity_schemes scheme", [s.scheme for s in self.identity_schemes])
        prefix = f"{self.country.removeprefix('zz')}-"
        codes = [s.code for s in self.subdivisions]
        for code in codes:
            if not code.startswith(prefix) or code == prefix:
                raise ValueError(f"subdivisions: {code!r} does not start with {prefix}")
        _refuse_duplicates("subdivisions code", codes)
        components = {tax.component for tax in self.taxes if tax.component}
        for i, rule in enumerate(self.subdivision_rules):
            if set(rule.when.subdivision_in or ()) - set(codes):
                raise ValueError(f"subdivision_rules row {i}: subdivision_in names a code not in subdivisions")
            if rule.component not in components:
                raise ValueError(f"subdivision_rules row {i}: {rule.component!r} is not a tax component of this pack")
        for entity, rows in self.fields.items():
            _refuse_duplicates(f"fields {entity} key", [str(row.get("key")) for row in rows])
        if extra := sorted(set(self.legal) - set(LEGAL_KEYS)):
            raise ValueError(f"legal: {', '.join(extra)} is not one of {', '.join(LEGAL_KEYS)}")


def _refuse_duplicates(noun: str, values: list[str]) -> None:
    if dupes := sorted({v for v in values if values.count(v) > 1}):
        raise ValueError(f"duplicate {noun} {', '.join(dupes)}")


class PaymentTermsPatch(BaseModel):
    terms: list[dict]


class ContactTagsPatch(BaseModel):
    tags: list[dict]  # Each: {name: str, color: str|None, category: str|None}


class ContactDefaultsPatch(BaseModel):
    defaults: dict


class TermsConditionsPatch(BaseModel):
    templates: list[dict]


class SettingsImportRecord(BaseModel):
    entity_id: str
    event_type: str
    data: dict
    source: str
    idempotency_key: str
    source_ts: str | None = None


class SettingsBatchImportRequest(BaseModel):
    records: list[SettingsImportRecord] = Field(..., max_length=500)


class UnitRecord(BaseModel):
    name: str
    label: str
    decimals: int
    unit_type: str = "quantity"  # "weight" | "pieces" | "quantity"


class UnitsPatch(BaseModel):
    units: list[UnitRecord]


class CompanyCreate(BaseModel):
    name: str


# ---------------------------------------------------------------------------
# Company profile
# ---------------------------------------------------------------------------

@router.post("", openapi_extra=agent_excluded("switch"))
async def create_company(
    payload: CompanyCreate,
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Create a new company linked to the current user. Returns JWT scoped to new company."""
    from celerp.credentials import issue_token_pair
    user = ctx.user
    company = await provision_additional_company(session, user=user, company_name=payload.name)
    try:
        await session.commit()
    except Exception as e:
        await session.rollback()
        logger.error("create_company failed: %s", e, exc_info=True)
        raise HTTPException(status_code=400, detail=t("company.err_could_not_create_company_e", e=e)) from e
    # Creating a company is a continuation of the current owner session: pass the
    # snonce it authenticated on so a concurrent revocation cannot be jumped over.
    return await issue_token_pair(session, user=user, company_id=company.id, expected_snonce=ctx.snonce)


@router.get("/me", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Read the company's profile and settings, such as its name, address, currency and fiscal year.")
async def me(
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await session.get(Company, company_id)
    if company is None:
        logger.warning("GET /companies/me: company_id %s not found in DB", company_id)
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    # current_role is the authoritative DB membership role; the UI gates
    # permissions on it rather than trusting the client-held token claims.
    return {
        "id": str(company.id),
        "name": company.name,
        "slug": company.slug,
        "settings": company.settings,
        "current_role": role,
    }


@router.get("/commercial-state", openapi_extra={"x-celerp-agent": True}, summary="Show the company's Celerp Connect plan state, such as active, trial or lapsed.")
async def commercial_state(_: None = require_permission("manage_integrations")) -> dict:
    """Return the live commercial state the API process holds from the relay WS
    push, for the separate UI process to read over an authenticated seam.

    The UI runs in its own process and cannot see these in-process globals, so it
    reads them here. Gated at the same permission as the settings pages that
    consume it, so tab visibility stays consistent with page access. Only
    non-secret entitlement fields are returned; the co-resident config secrets
    are never read by this path.
    """
    from celerp.gateway.state import (
        get_commercial_context,
        get_commercial_mode,
        get_feature_flags,
        get_partner_identity,
    )
    return {
        "feature_flags": get_feature_flags(),
        "commercial_context": get_commercial_context(),
        "partner_identity": get_partner_identity(),
        "commercial_mode": get_commercial_mode(),
    }


@router.patch("/me", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/general"}, summary="Change the company's profile, such as its name, address or tax number.")
async def patch_me(payload: CompanyPatch, company_id=Depends(get_current_company_id), _: None = require_permission("manage_company_settings"), session: AsyncSession = Depends(get_session)) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    if payload.name is not None:
        company.name = payload.name.strip()
    out: dict = {"ok": True}
    # Merge (PATCH semantics): a partial settings payload must not wipe other keys,
    # and a name-only patch leaves the settings as they are.
    if payload.settings:
        values = dict(payload.settings)
        fingerprint = values.pop("tax_ids_fingerprint", None)
        # Only the general settings change here; every other key has its own route,
        # which checks its own permission and rules (celerp.services.company_settings).
        require_general(values)
        merged = {**(company.settings or {}), **values}
        if "tax_ids" in values:
            current = (company.settings or {}).get("tax_ids") or []
            refuse_stale(current, fingerprint, "tax_id.err_stale")
            merged["tax_ids"] = checked_rows(values["tax_ids"], current, merged)
            merged.pop("tax_id", None)
            out["tax_id_messages"] = identity_messages(merged["tax_ids"], merged)
        if "timezone" in values:
            try:
                business_timezone(values.get("timezone"))
            except Refused as exc:
                raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
        require_phone(values.get("phone"))
        if "document_language" in values:
            require_document_language(values["document_language"])
        if "country" in values:
            # Saving the country applies nothing: Update localization applies its pack.
            if refusal := country_refusal(values["country"]):
                raise HTTPException(status_code=422, detail=refusal)
            if country := tax_country(values["country"]):
                merged["country"] = country
            else:
                merged.pop("country")
        company.settings = merged
    await session.commit()
    return out


_LOGO_AGENT = {"x-celerp-agent": True, "x-celerp-agent-check": "/finance/company-details"}


@router.get("/me/logo", openapi_extra=agent_excluded("internal"))
async def get_logo(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> Response:
    """The company's own logo, for its signed-in users only."""
    logo = ((await session.get(Company, company_id)).settings or {}).get("logo")
    content = await read_company_file(company_id, logo["url"], MAX_LOGO_BYTES) if logo else None
    if content is None:
        raise HTTPException(status_code=404, detail=t("error.err_not_found"))
    return Response(content, media_type=inert_media_type(logo["mime"]), headers={"X-Content-Type-Options": "nosniff", "ETag": f'"{company_file_name(company_id, logo["url"])}"'})


@router.post("/me/logo", openapi_extra={**upload_body(), **_LOGO_AGENT}, summary="Set the company's logo, a PNG, JPG or WebP picture, replacing the one it has.")
async def set_logo(request: Request, company_id=Depends(get_current_company_id),
                   _: None = require_permission("manage_company_settings"),
                   session: AsyncSession = Depends(get_session)) -> dict:
    async with uploaded_form(request, session) as form:
        upload = form["file"]
        content = await upload.read()
        mime = await asyncio.to_thread(logo_mime, content)
        async with storing(session, company_id) as store:
            # Stored before the company is locked, so a slow store holds up none of its other work.
            meta = await store.file(content, upload.filename, mime)
            company = await locked_company(session, company_id)
            before = (company.settings or {}).get("logo")
            logo = {k: meta[k] for k in ("url", "filename", "size", "mime")}
            company.settings = {**(company.settings or {}), "logo": logo}
    await _drop_old_logo(company_id, before)
    return {"logo": logo}


@router.delete("/me/logo", openapi_extra=_LOGO_AGENT, summary="Remove the company's logo.")
async def remove_logo(company_id=Depends(get_current_company_id), _: None = require_permission("manage_company_settings"),
                      session: AsyncSession = Depends(get_session)) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    before = (company.settings or {}).get("logo")
    company.settings = {k: v for k, v in (company.settings or {}).items() if k != "logo"}
    await session.commit()
    await _drop_old_logo(company_id, before)
    return {"ok": True}


async def _drop_old_logo(company_id, logo: dict | None) -> None:
    """The change is saved by now, so a file that cannot be deleted is left behind, not an error."""
    try:
        await delete_logo_file(company_id, logo)
    except Exception:
        logger.warning("could not delete the old logo of company %s", company_id, exc_info=True)


class BooksPatch(BaseModel):
    currency: str | None = None
    fiscal_year_start: str | None = None
    import_vat_recoverable_default: object = None
    stripe_deposit_account: object = None
    stripe_payout_bank: object = None
    woocommerce_deposit_account: object = None
    opening_balance_date: object = None


async def _check_books_change(session: AsyncSession, company_id, current: dict, key: str, value) -> object:
    """The value to store for one books setting, or a keyed refusal saying what to do."""
    from celerp.accounting_roles import refusal
    from celerp.services.currencies import CURRENCY_CODES

    if key == "currency":
        value = str(value).strip().upper()
        # Books kept in a currency ISO 4217 has since withdrawn keep it; none is moved to one.
        if value not in CURRENCY_CODES and value != current.get("currency"):
            raise HTTPException(status_code=422, detail=refusal(
                "company.currency_unknown",
                f"{value} is not a currency Celerp knows. Pick a currency from the list.", currency=value))
        held = current.get("currency")
        if held and held != value:
            from celerp.services.demo import has_own_books
            if await has_own_books(session, company_id):
                raise HTTPException(status_code=409, detail=refusal(
                    "company.currency_has_postings",
                    f"The books are kept in {held} and entries are already posted in it, so the "
                    "currency cannot change. Start a new company to keep books in another currency.",
                    currency=held))
        return value
    if key == "fiscal_year_start":
        from celerp.services.periods import FISCAL_YEAR_STARTS
        if value not in FISCAL_YEAR_STARTS:
            raise HTTPException(status_code=422, detail=refusal(
                "company.fiscal_year_start_invalid",
                f"{value} is not a fiscal year start. Pick the first day of a month, as MM-01.",
                value=str(value)))
        return value
    if key == "opening_balance_date":
        if value is None or value == "":
            return None
        try:
            if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
                raise ValueError  # fromisoformat also reads week dates (2026-W41-6) and basic forms
            return date.fromisoformat(value).isoformat()
        except ValueError:
            raise HTTPException(status_code=422, detail=refusal(
                "company.opening_balance_date_invalid",
                f"{value} is not a date. Enter the date the opening balances are stated at, "
                "as YYYY-MM-DD, or leave it empty.", value=str(value))) from None
    if key == "import_vat_recoverable_default":
        if not isinstance(value, bool):
            raise HTTPException(status_code=422, detail=refusal(
                "company.import_vat_default_invalid",
                "Import VAT recovery must be on or off. Send true or false."))
        return value
    # A deposit account: empty is the default account; the payout bank: empty is none chosen.
    if value is None or (isinstance(value, str) and value == ""):
        return value
    from celerp.modules.boundary import require_on
    if key == "stripe_payout_bank":
        require_on(current, CHART_MODULE)
        from celerp_accounting.models import BankAccount
        if not isinstance(value, str) or (await session.execute(select(BankAccount.id).where(
                BankAccount.company_id == company_id, BankAccount.chart_account_code == value,
                BankAccount.is_active.is_(True)))).first() is None:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "connectors.deposit_unknown_account", code=str(value)))
        return value
    require_on(current, "celerp-docs")
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=refusal(
            "company.deposit_account_not_code",
            "Deposit account must be an account code or empty."))
    from celerp_docs.routes_payments import require_online_deposit_account
    await require_online_deposit_account(session, company_id, value)
    return value


@router.patch("/me/books", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/accounting"}, summary="Change the settings the books depend on, such as the company currency and the fiscal year start.")
async def patch_books(
    payload: BooksPatch,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Change the settings the books depend on: the currency (fixed once the company
    has posted entries of its own), the fiscal year start, the opening balance date, the
    import VAT default and the online deposit accounts. Each change records who made it and when."""
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    sent = payload.model_dump(exclude_unset=True)
    settings = dict(company.settings or {})
    changed = set()
    for key in sorted(BOOKS_KEYS & set(sent)):
        value = await _check_books_change(session, company_id, settings, key, sent[key])
        if settings.get(key) != value:
            settings[key] = value
            record_change(settings, key, user.id)
            changed.add(key)
    company.settings = settings
    if "currency" in changed:
        await _books_currency_set(session, company_id)
        # Sample records follow the books' currency while the company keeps no books of its own.
        from celerp.modules.slots import fire_lifecycle
        await fire_lifecycle("demo_records", session=session, company_id=company_id, user_id=user.id)
    await session.commit()
    return {key: settings.get(key) for key in sorted(BOOKS_KEYS)}


@router.patch("/me/role-permissions", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/members"}, summary="Grant or remove one permission for one role in the company's permission matrix.")
async def patch_role_permissions(
    payload: RolePermissionPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_permissions"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Toggle one (permission, role) cell from the matrix.

    Owner-only (manage_permissions is a fixed owner row, so no owner can revoke
    their own ability to edit permissions). A toggle names a (permission, role)
    cell and whether that role should now hold the permission; only that role's
    membership changes - every other role keeps the grant it already had.
    """
    perm = next((p for p in PERMISSIONS if p.key == payload.perm_key), None)
    if perm is None:
        raise HTTPException(status_code=422, detail=t("settings.unknown_permission", perm_key=payload.perm_key))
    if payload.role_key not in ROLE_LEVELS:
        raise HTTPException(status_code=422, detail=t("company.err_unknown_role_role_key", role_key=payload.role_key))
    if not perm.grantable:
        raise HTTPException(status_code=403, detail=t("company.err_permission_fixed"))

    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings or {})
    grants = dict(settings.get("role_grants") or {})
    # Seed from the currently RESOLVED set on first touch, so toggling one role
    # leaves every other role's grant exactly as it is today.
    roles = set(resolved_grant_roles(settings, perm.key))
    if payload.granted:
        roles.add(payload.role_key)
    else:
        roles.discard(payload.role_key)
    # Floor guard: no override may drop the permission below its floor role.
    if payload.granted and ROLE_LEVELS[payload.role_key] < ROLE_LEVELS[perm.floor_role]:
        raise HTTPException(
            status_code=422,
            detail=t("company.err_permission_floor", role=t(f"settings.{perm.floor_role}")),
        )
    grants[perm.key] = sorted(roles, key=lambda r: ROLE_LEVELS[r])
    settings["role_grants"] = grants
    company.settings = settings
    await session.commit()
    return {"ok": True, "perm_key": perm.key, "roles": grants[perm.key]}


# A side-menu write names the revision it replaces, so a second tab or API client cannot
# overwrite choices it never read.
_NAV_IF_MATCH = Annotated[str | None, Header(
    alias="If-Match", description="The ETag GET /companies/me/nav-overrides returned for the choices this write replaces.")]
_NAV_WRITE_RESPONSES = {
    412: {"description": "If-Match names an older revision: the choices changed since they were read. "
                         "Read them again and reapply the change."},
    428: {"description": "If-Match is missing. Read the choices first and send their ETag."},
}


@router.get("/me/nav-overrides", responses={200: {"headers": {"ETag": {
    "description": "The revision of these choices, for If-Match on a write.", "schema": {"type": "string"}}}}}, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Read the company's side menu choices: which entries and groups are hidden and their order.")
async def get_nav_overrides(
    response: Response,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """The company's side-menu choices: hidden entries and groups, and their order. The ETag
    header names their revision; a PATCH or DELETE sends it back as If-Match."""
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    stored = (company.settings or {}).get(nav_overrides.KEY) or {}
    response.headers["ETag"] = nav_overrides.revision(stored)
    return {field: list(stored.get(field) or []) for field in nav_overrides.FIELDS}


async def _nav_overrides_for_write(expected: str | None, session: AsyncSession, company_id) -> tuple[Company, dict]:
    """The locked company and a copy of its settings, once the write names (``expected``, its
    If-Match) the revision it replaces: refused with 428 without it and 412 when it is older,
    each saying what to do."""
    if expected is None:
        raise HTTPException(status_code=428, detail=t("settings_menu.err_version_required"))
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings or {})
    if expected != nav_overrides.revision(settings.get(nav_overrides.KEY)):
        raise HTTPException(status_code=412, detail=t("settings_menu.err_changed"))
    return company, settings


@router.patch("/me/nav-overrides", responses=_NAV_WRITE_RESPONSES, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/menu"}, summary="Change which side menu entries and groups the company hides and the order they appear in.")
async def patch_nav_overrides(
    payload: NavOverridesPatch,
    if_match: _NAV_IF_MATCH = None,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_permissions"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Replace the company's side-menu choices.

    Gated like the role-permission matrix (manage_permissions, owner only), because what the menu
    shows is part of what each role is offered. The choices only hide and reorder entries a role's
    permissions already show; they cannot grant access, and Settings cannot be hidden. Saving no
    choices at all is the same as a reset.

    If-Match must name the revision GET returned as ETag: without it the write is refused with
    428, and with an older one (the choices changed since) with 412.
    """
    cleaned = nav_overrides.normalize(payload.model_dump())
    company, settings = await _nav_overrides_for_write(if_match, session, company_id)
    if cleaned:
        settings[nav_overrides.KEY] = cleaned
    else:
        settings.pop(nav_overrides.KEY, None)
    company.settings = settings
    await session.commit()
    return {field: cleaned.get(field, []) for field in nav_overrides.FIELDS}


@router.delete("/me/nav-overrides", responses=_NAV_WRITE_RESPONSES, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/menu"}, summary="Put the side menu back to its default entries and order.")
async def reset_nav_overrides(
    if_match: _NAV_IF_MATCH = None,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_permissions"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Put the side menu back to its default entries and order.

    If-Match must name the revision GET returned as ETag: without it the reset is refused with
    428, and with an older one (the choices changed since) with 412.
    """
    company, settings = await _nav_overrides_for_write(if_match, session, company_id)
    settings.pop(nav_overrides.KEY, None)
    company.settings = settings
    await session.commit()
    return {field: [] for field in nav_overrides.FIELDS}


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

@router.get("/import/template", response_class=PlainTextResponse, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True, "x-celerp-agent-download": "/companies/import/template"}, summary="Download the spreadsheet template for importing company settings.")
async def import_settings_template():
    return PlainTextResponse(
        "entity_id,event_type,idempotency_key\n",
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=settings.csv"},
    )


@router.post("/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-idempotent": True, "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records"}, summary="Import a batch of company settings rows from a spreadsheet.")
async def batch_import_settings(
    body: SettingsBatchImportRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    from sqlalchemy import select as _select
    from celerp.models.ledger import LedgerEntry

    await lock_company(session, company_id)
    keys = [r.idempotency_key for r in body.records]
    existing_keys = set((await session.execute(
        _select(LedgerEntry.idempotency_key).where(
            LedgerEntry.company_id == company_id,
            LedgerEntry.idempotency_key.in_(keys),
        )
    )).scalars().all())

    created = skipped = 0
    errors: list[str | dict] = []
    for rec in body.records:
        # This legacy transport is a company snapshot import, not arbitrary access
        # to the system-event namespace. User/API-key/backup/migration events have
        # different owners and must never be emitted against the company projection.
        if rec.event_type != "sys.company.created":
            if len(errors) < 10:
                errors.append(record_refused(rec.entity_id, "not_import_safe", event_type=rec.event_type))
            skipped += 1
            continue
        if rec.idempotency_key in existing_keys:
            skipped += 1
            continue
        try:
            entry = await emit_event(
                session,
                company_id=company_id,
                entity_id=str(company_id),
                entity_type="company",
                event_type=rec.event_type,
                data=rec.data,
                actor_id=user.id,
                location_id=None,
                source=rec.source,
                idempotency_key=rec.idempotency_key,
                metadata_={"source_ts": rec.source_ts} if rec.source_ts else {},
            )
            existing_keys.add(rec.idempotency_key)
            # A concurrent import of the same file can write the row first.
            if getattr(entry, "was_deduped", False):
                skipped += 1
            else:
                created += 1
        except Exception as exc:
            if len(errors) < 10:
                errors.append(row_refusal(rec.entity_id, exc))

    await session.commit()
    return BatchImportResult(created=created, skipped=skipped, errors=errors)


@router.post("/me/locations", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Add a new location, such as a warehouse, shop or office, where stock can be kept.")
async def create_location(
    payload: LocationCreate,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    # Company first, then the location, as patch_location.
    await lock_company(session, company_id)
    check_subdivision(payload.address, await current_settings(session, company_id))
    loc = Location(
        id=uuid.uuid4(),
        company_id=company_id,
        name=payload.name,
        type=payload.type,
        address=payload.address,
        is_default=False,
    )
    session.add(loc)
    await _flush_location(session, payload.name)
    if payload.is_default:
        await make_default_location(session, company_id, loc)
    await session.commit()
    return {"id": str(loc.id)}


async def _flush_location(session: AsyncSession, name: str) -> None:
    """Write a location's name now, refusing a name the company already uses with a message
    naming it. Runs before any later query, which would otherwise flush the name first and
    fail outside this check."""
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        if "uq_location_company_name" not in str(exc.orig):
            raise
        raise HTTPException(status_code=409, detail=t("company.err_location_name_taken", name=name))


class LocationBatchImportRequest(BaseModel):
    records: list[dict] = Field(..., max_length=500)


@router.post("/me/locations/import/batch", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory", "x-celerp-agent-selection": "records"}, summary="Import a batch of locations from a spreadsheet.")
async def import_locations_batch(
    payload: LocationBatchImportRequest,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await lock_company(session, company_id)
    rows = (await session.execute(select(Location).where(Location.company_id == company_id))).scalars().all()
    existing = {r.name for r in rows}
    # The first imported location becomes the default only when the company has none yet and
    # no row marks one; a row marked ``is_default`` wins over that, the last one marked over
    # an earlier one (both through make_default_location, so at most one default ever holds).
    first: Location | None = None
    marked: Location | None = None
    created = skipped = 0
    errors: list[dict] = []
    for i, rec in enumerate(payload.records):
        name = (rec.get("name") or "").strip()
        loc_type = (rec.get("type") or "warehouse").strip()
        if not name:
            errors.append(row_refusal(row_n(i), catalog_refusal("settings.name_required")))
            continue
        if name in existing:
            skipped += 1
            continue
        loc = Location(id=uuid.uuid4(), company_id=company_id, name=name, type=loc_type, is_default=False)
        session.add(loc)
        first = first or loc
        if row_flag(rec.get("is_default", False)):
            marked = loc
        existing.add(name)
        created += 1
    if marked is not None:
        await make_default_location(session, company_id, marked)
    elif first is not None and not any(r.is_default for r in rows):
        await make_default_location(session, company_id, first)
    await session.commit()
    return {"created": created, "skipped": skipped, "failed": len(errors), "errors": errors}


@router.get("/me/locations", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the company's locations, such as warehouses, shops and offices.")
async def list_locations(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    rows = (await session.execute(select(Location).where(Location.company_id == company_id))).scalars().all()
    items = [{"id": str(r.id), "name": r.name, "type": r.type, "address": r.address, "is_default": r.is_default} for r in rows]
    return {"items": items, "total": len(items)}


@router.patch("/me/locations/{location_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Change a location's name, address or type.")
async def patch_location(
    location_id: str,
    payload: LocationPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    try:
        loc_uuid = uuid.UUID(location_id)
    except ValueError:
        raise HTTPException(status_code=400, detail=t("company.err_location_invalid"))
    # Company first, then the location: the order an import commit takes them in, so the two
    # wait instead of deadlocking.
    await lock_company(session, company_id)
    loc = await session.get(Location, loc_uuid)
    if loc is None or loc.company_id != company_id:
        raise HTTPException(status_code=404, detail=t("company.err_location_not_found"))
    if payload.name is not None:
        loc.name = payload.name
        await _flush_location(session, payload.name)
    if payload.address is not None:
        check_subdivision(payload.address, await current_settings(session, company_id))
        loc.address = payload.address
    if payload.type is not None:
        loc.type = payload.type
    if payload.is_default:
        await make_default_location(session, company_id, loc)
    elif payload.is_default is not None:
        loc.is_default = False
    await session.commit()
    return {"id": str(loc.id), "name": loc.name, "type": loc.type, "address": loc.address,
            "is_default": loc.is_default}


@router.delete("/me/locations/{location_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Delete a location that no longer holds any stock.")
async def delete_location(
    location_id: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from celerp.models.projections import Projection
    from sqlalchemy import func as _func
    try:
        loc_uuid = uuid.UUID(location_id)
    except ValueError:
        raise HTTPException(status_code=400, detail=t("company.err_location_invalid"))
    # Company first, then the location, as patch_location. The location is locked before the
    # item count: an import naming this location holds it until the import commits, so the
    # count below includes the items it placed here.
    await lock_company(session, company_id)
    loc = (await session.execute(
        select(Location).where(Location.id == loc_uuid, Location.company_id == company_id)
        .with_for_update().execution_options(populate_existing=True)
    )).scalar_one_or_none()
    if loc is None:
        raise HTTPException(status_code=404, detail=t("company.err_location_not_found"))
    if loc.is_default:
        raise HTTPException(status_code=409, detail=t("company.err_location_default"))
    # Items are counted as items; any other record placed here (a fixed asset) as an asset.
    counts = dict((await session.execute(
        select(Projection.entity_type, _func.count()).where(
            Projection.company_id == company_id,
            Projection.location_id == loc_uuid,
        ).group_by(Projection.entity_type)
    )).all())
    item_count = counts.pop("item", 0)
    if item_count > 0:
        raise HTTPException(
            status_code=409,
            detail=t("company.err_location_in_use", count=item_count),
        )
    if counts:
        raise HTTPException(
            status_code=409,
            detail=t("company.err_location_has_assets", count=sum(counts.values())),
        )
    await session.delete(loc)
    await session.commit()
    return {"ok": True}



@router.get("/me/users", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True, "x-celerp-agent-result-permissions": ["manage_users"]}, summary="List the company's members with their roles and whether they are active.")
async def list_users(
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    settings: dict = Depends(get_current_company_settings),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Every role sees who the members are; their email addresses go only to a role that
    can manage users (``email`` is None otherwise, so the shape stays the same)."""
    emails = role_has_permission(settings, role, "manage_users")
    rows = (
        await session.execute(
            select(User, UserCompany.role, UserCompany.is_active).join(UserCompany, UserCompany.user_id == User.id).where(
                UserCompany.company_id == company_id
            )
        )
    ).all()
    items = [
        {"id": str(u.id), "email": u.email if emails else None, "name": u.name, "role": normalize_role(role), "is_active": uc_active,
         "is_install_owner": bool(u.is_install_owner)}
        for u, role, uc_active in rows
    ]
    return {"items": items, "total": len(items)}


@router.post("/me/users/{user_id}/installation-owner", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/members"}, summary="Hand installation-wide authority over to another active member of this company.")
async def transfer_install_owner(
    user_id: uuid.UUID,
    company_id=Depends(get_current_company_id),
    owner: User = Depends(require_install_owner),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Transfer installation-wide authority to an active user in this company.

    The login rows come before the company lock (tests/lock_rank.py RANKS, as a sign-in
    takes them); the company is held for the membership and the notice the transfer
    leaves there. Logins are locked FOR NO KEY UPDATE: a sign-in holding the login's
    session state still writes the rows that name the login, so this never waits on it
    while it waits here."""
    # Both logins in one statement, in id order, so two transfers lock them alike.
    logins = (await session.execute(
        select(User).where(or_(User.is_install_owner.is_(True), User.id == user_id))
        .order_by(User.id).with_for_update(key_share=True)
    )).scalars().all()
    current = next((u for u in logins if u.is_install_owner), None)
    if current is None or current.id != owner.id:
        raise HTTPException(status_code=403, detail=t("company.err_installation_owner_access_required"))
    if current.id == user_id:
        return {"ok": True}

    target = next((u for u in logins if u.id == user_id), None)
    await lock_company(session, company_id)
    membership = (await session.execute(
        select(UserCompany).where(
            UserCompany.user_id == user_id,
            UserCompany.company_id == company_id,
            UserCompany.is_active.is_(True),
        ).with_for_update()
    )).scalar_one_or_none()
    if target is None or not target.is_active or membership is None:
        from celerp.accounting_roles import refusal
        raise HTTPException(status_code=400, detail=refusal(
            "company.install_owner_not_active_member",
            "Installation owner must be an active user in this company."))

    current.is_install_owner = False
    await session.flush()
    target.is_install_owner = True
    from celerp.notifications import service as notif_service
    await notif_service.create_keyed(
        session, company_id, "system", "notif.install_owner", {"name": current.name or current.email},
        user_id=target.id, action_url="/settings/general?tab=users", priority="high",
    )
    await session.commit()
    return {"ok": True}


class StaffPasswordBody(BaseModel):
    new_password: str


async def _company_owner(caller_role: str = Depends(get_current_role)) -> None:
    """Only the company owner may set a member's password."""
    if caller_role != "owner":
        raise HTTPException(status_code=403, detail=t("users.reset_password_owner_only"))


agent_gate(_company_owner, "owner")


async def _staff_reset_target(
    session: AsyncSession, company_id, caller: User, user_id: uuid.UUID, *, lock: bool,
) -> User:
    """The staff member whose password the owner may set, or the refusal that says
    why not and who can. With lock, the rows are held for the reset that follows."""
    target_q = select(User).where(User.id == user_id)
    if lock:
        # The user's row, then the company, then the memberships: the order patch_user
        # takes them in, so a role change made at the same moment waits or is seen. FOR NO
        # KEY UPDATE, as patch_user: a sign-in of this user may hold their session state,
        # which ending their sessions waits for, and still has to write its session record
        # (a key share on the login).
        target_q = target_q.with_for_update(key_share=True)
    target = (await session.execute(target_q)).scalar_one_or_none()
    if lock:
        await lock_company(session, company_id)
    links = [] if target is None else (await session.execute(
        select(UserCompany).where(UserCompany.user_id == user_id, UserCompany.is_active.is_(True))
    )).scalars().all()
    if not target or not target.is_active or company_id not in {link.company_id for link in links}:
        raise HTTPException(status_code=404, detail=t("company.err_user_not_found"))
    if target.id == caller.id:
        raise HTTPException(status_code=403, detail=t("users.reset_password_not_self"))
    if target.is_install_owner or any(normalize_role(link.role) == "owner" for link in links):
        raise HTTPException(status_code=403, detail=t("users.reset_password_not_owners"))
    if not caller.is_install_owner:
        owned = set((await session.execute(
            select(UserCompany.company_id).where(
                UserCompany.user_id == caller.id, UserCompany.role == "owner", UserCompany.is_active.is_(True))
        )).scalars())
        if any(link.company_id not in owned for link in links):
            raise HTTPException(status_code=403, detail=t("users.reset_password_other_company"))
    return target


@router.get("/me/users/{user_id}/password", dependencies=[Depends(_company_owner)], openapi_extra={"x-celerp-agent": True}, summary="Show whether the user may set a new password for this member.")
async def can_reset_user_password(
    user_id: uuid.UUID,
    company_id=Depends(get_current_company_id),
    caller: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Whether the caller may set this member's password, answered before they type
    one: the same refusal the reset itself gives."""
    await _staff_reset_target(session, company_id, caller, user_id, lock=False)
    return {"ok": True}


@router.post("/me/users/{user_id}/password", dependencies=[Depends(_company_owner)], openapi_extra=agent_excluded("secret"))
async def reset_user_password(
    user_id: uuid.UUID,
    payload: StaffPasswordBody,
    company_id=Depends(get_current_company_id),
    caller: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """An owner sets a new password for a member of their company who is not an owner;
    the member's sessions end and they are told who did it at their next sign-in. A
    member who also works for a company the caller does not own is the installation
    owner's to reset."""
    from celerp.services.password_reset import reset_password

    target = await _staff_reset_target(session, company_id, caller, user_id, lock=True)
    try:
        await reset_password(session, target, payload.new_password, method="owner", by_user=caller)
    except ValueError:
        raise HTTPException(status_code=422, detail=t("auth.password_too_short"))
    return {"ok": True}


def _assert_role_assignable(caller_role: str, target_role: str) -> None:
    """A holder of manage_users may not assign a role above their own. The matrix can
    grant manage_users down to any role, so this ceiling is what stops that from
    becoming a self-promotion path."""
    if ROLE_LEVELS[target_role] > ROLE_LEVELS[caller_role]:
        raise HTTPException(status_code=403, detail=t("company.err_role_above_own"))


@router.post("/me/users", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/members", "x-celerp-agent-generated-secret": "password"}, summary="Add a new member to the company with their name, email and role.")
async def create_user(
    payload: UserCreate,
    company_id=Depends(get_current_company_id),
    caller_role: str = Depends(get_current_role),
    _: None = require_permission("manage_users"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from celerp.models.accounting import UserCompany

    if payload.role not in ROLE_LEVELS:
        raise HTTPException(400, t("company.err_invalid_role_must_one_role_levels", role_levels=', '.join(sorted(ROLE_LEVELS, key=ROLE_LEVELS.get))))
    _assert_role_assignable(caller_role, payload.role)

    # The user's row is held, or inserted, before the company lock (tests/lock_rank.py
    # RANKS, as a sign-in takes them): a known email is linked, a new one becomes a user.
    user = (await session.execute(
        select(User).where(User.email == payload.email).with_for_update(read=True, key_share=True)
    )).scalar_one_or_none()
    # A linked member keeps their own password, so the generated one is never shown.
    linked = user is not None
    if user is None:
        # Only the branch that actually creates a new password hash enforces the length
        # policy; linking an existing global user never touches this password field.
        try:
            validate_password(payload.password)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=t("auth.err_password_must_at_least_min_password", min_password_length=MIN_PASSWORD_LENGTH),
            )
        user = User(
            id=uuid.uuid4(),
            email=payload.email,
            name=payload.name,
            auth_hash=hash_password(payload.password),
            is_active=True,
        )
        session.add(user)
        try:
            await session.flush()  # persist user first so FK on user_companies is satisfied
        except Exception as e:
            await session.rollback()
            logger.error("create_user failed: %s", e, exc_info=True)
            raise HTTPException(status_code=400, detail=t("company.err_user_not_added")) from e
    await lock_company(session, company_id)
    if (await session.execute(
        select(UserCompany.id).where(UserCompany.user_id == user.id, UserCompany.company_id == company_id)
    )).scalar_one_or_none():
        raise HTTPException(status_code=400, detail=t("company.err_user_already_member"))
    session.add(UserCompany(id=uuid.uuid4(), user_id=user.id, company_id=company_id, role=payload.role))
    try:
        await session.commit()
    except Exception as e:
        await session.rollback()
        logger.error("create_user failed: %s", e, exc_info=True)
        raise HTTPException(status_code=400, detail=t("company.err_user_not_added")) from e
    return {"id": str(user.id), "linked": linked}


@router.patch("/me/users/{user_id}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/members"}, summary="Change a member's name, role or whether they are active.")
async def patch_user(
    user_id: uuid.UUID,
    payload: UserPatch,
    company_id=Depends(get_current_company_id),
    caller_role: str = Depends(get_current_role),
    _: None = require_permission("manage_users"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from celerp.models.accounting import UserCompany
    from sqlalchemy import func as _func

    # The user's row before the company (tests/lock_rank.py RANKS, as a sign-in takes them).
    # FOR NO KEY UPDATE: a sign-in of this user may hold their session state, which
    # invalidate_sessions below waits for, and still has to write its session record (a
    # key share on the login).
    user = (await session.execute(
        select(User).where(User.id == user_id).with_for_update(key_share=True)
    )).scalar_one_or_none()
    await lock_company(session, company_id)
    link = (await session.execute(
        select(UserCompany).where(
            UserCompany.user_id == user_id,
            UserCompany.company_id == company_id,
        ).with_for_update()
    )).scalar_one_or_none()
    if not user or not link:
        raise HTTPException(status_code=404, detail=t("company.err_user_not_found"))
    # A holder of manage_users may not modify a user whose role outranks their own.
    # Compare on the normalized role so a legacy membership (e.g. salesperson) is
    # ranked at its current level (operator) rather than falling to level 0.
    if ROLE_LEVELS.get(normalize_role(link.role), 0) > ROLE_LEVELS[caller_role]:
        raise HTTPException(status_code=403, detail=t("company.err_user_above_own"))
    # Track whether any security-sensitive field actually changes. A role change
    # or a membership active-state change must rotate the target's session state
    # so their existing access AND refresh tokens are rejected on next use. Only
    # the membership is editable here: the global User name and password are not,
    # so a company admin can never overwrite fields shared across tenants.
    security_change = False
    if payload.role is not None:
        if payload.role not in ROLE_LEVELS:
            raise HTTPException(400, t("company.err_invalid_role_must_one_role_levels", role_levels=', '.join(sorted(ROLE_LEVELS, key=ROLE_LEVELS.get))))
        # Nor may they promote anyone above their own role.
        _assert_role_assignable(caller_role, payload.role)
        # Guard: cannot demote the last active owner
        old_level = ROLE_LEVELS.get(normalize_role(link.role), 0)
        new_level = ROLE_LEVELS.get(payload.role, 0)
        if old_level >= ROLE_LEVELS["owner"] and new_level < ROLE_LEVELS["owner"]:
            owner_count = (
                await session.execute(
                    select(_func.count()).where(
                        UserCompany.company_id == company_id,
                        UserCompany.role == "owner",
                        UserCompany.is_active.is_(True),
                    )
                )
            ).scalar()
            if owner_count <= 1:
                raise HTTPException(status_code=400, detail=t("company.err_last_owner_demote"))
        if payload.role != link.role:
            security_change = True
        link.role = payload.role
    if payload.is_active is not None:
        if payload.is_active is False and link.is_active:
            if normalize_role(link.role) == "owner":
                owner_count = (
                    await session.execute(
                        select(_func.count()).where(
                            UserCompany.company_id == company_id,
                            UserCompany.role == "owner",
                            UserCompany.is_active.is_(True),
                        )
                    )
                ).scalar()
                if owner_count <= 1:
                    raise HTTPException(
                        status_code=400,
                        detail=t("company.err_last_owner_deactivate"),
                    )

            if user.is_install_owner:
                # The installation owner keeps access to every active company: only
                # after they hand that role to someone else can they be deactivated.
                raise HTTPException(status_code=400, detail=t("error.install_owner_deactivate"))

        if payload.is_active != link.is_active:
            security_change = True
        link.is_active = payload.is_active
    if security_change:
        # invalidate_sessions commits this same session, so the membership
        # change and nonce rotation are one transaction: neither can persist
        # without the other.
        from celerp.services.session_tracker import invalidate_sessions
        await invalidate_sessions(session, str(user_id))
    else:
        await session.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Item schema configuration
# ---------------------------------------------------------------------------

from celerp.services.field_schema import COST_SCHEMA_KEYS  # noqa: F401 re-export
from celerp.services.field_schema import DEFAULT_ITEM_SCHEMA  # noqa: F401 re-export
from celerp.services.field_schema import get_effective_field_schema  # noqa: F401 re-export
from celerp.services.field_schema import reject_system_item_fields


@router.get("/me/item-schema", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"]}, summary="Read the item fields the company uses, with their labels, types and which are shown.")
async def get_item_schema(company_id=Depends(get_current_company_id), role: str = Depends(get_current_role), settings: dict = Depends(get_current_company_settings), session: AsyncSession = Depends(get_session)) -> list[dict]:
    schema = await get_effective_field_schema(session, company_id)
    if not role_has_permission(settings, role, "view_inventory_costs"):
        schema = [f for f in schema if f.get("key") not in COST_SCHEMA_KEYS]
    return schema


@router.patch("/me/item-schema", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Change the item fields the company uses, such as adding a field or renaming its label.")
async def patch_item_schema(
    payload: ItemSchemaPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    reject_system_item_fields(dict.fromkeys(f.key for f in payload.fields))
    settings = dict(company.settings)
    settings["item_schema"] = [f.model_dump() for f in payload.fields]
    company.settings = settings
    await session.commit()
    return {"ok": True, "field_count": len(payload.fields)}


# ---------------------------------------------------------------------------
# Category schema - per-category attribute column definitions
# ---------------------------------------------------------------------------

@router.get("/me/category-schema/{category}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Read the extra item fields one category uses.")
async def get_category_schema(category: str, company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    from celerp.services.field_schema import all_category_schemas
    return all_category_schemas(company.settings or {}).get(category, [])


@router.patch("/me/category-schema/{category}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Change the extra item fields one category uses.")
async def patch_category_schema(
    category: str,
    payload: CategorySchemaPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    reject_system_item_fields(dict.fromkeys(f.key for f in payload.fields))
    settings = dict(company.settings)
    cat_schemas = dict(settings.get("category_schemas") or {})
    cat_schemas[category] = [f.model_dump() for f in payload.fields]
    settings["category_schemas"] = cat_schemas
    company.settings = settings
    await session.commit()
    return {"ok": True, "category": category, "field_count": len(payload.fields)}


@router.get("/me/company-category-schemas", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the item field sets the company defined for its own categories.")
async def get_company_category_schemas(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    """Return only company-level category schemas (no module defaults). Used to determine which categories the user explicitly applied."""
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return dict(company.settings.get("category_schemas") or {})


@router.get("/me/category-display-names", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the display name of every item category.")
async def get_category_display_names(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    """Return display names keyed by category slug."""
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return dict(company.settings.get("category_display_names") or {})


@router.get("/me/category-schemas", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the item fields of every category, including the defaults modules provide.")
async def get_all_category_schemas(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    """Return all category schemas keyed by category name (module defaults plus company overrides)."""
    from celerp.services.field_schema import all_category_schemas
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return all_category_schemas(company.settings)


# ---------------------------------------------------------------------------
# Category CRUD
# ---------------------------------------------------------------------------

def _slugify_category(name: str) -> str:
    import re
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


@router.post("/me/categories", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Add a new item category.")
async def create_category(
    payload: dict,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail=t("settings.name_required"))
    key = _slugify_category(name)
    if not key:
        raise HTTPException(status_code=422, detail=t("company.err_name_no_letters"))
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings or {})
    cat_schemas = dict(settings.get("category_schemas") or {})
    if key in cat_schemas:
        raise HTTPException(status_code=409, detail=t("company.err_category_exists", name=name))
    cat_schemas[key] = []
    settings["category_schemas"] = cat_schemas
    display_names = dict(settings.get("category_display_names") or {})
    display_names[key] = name
    settings["category_display_names"] = display_names
    company.settings = settings
    await session.commit()
    return {"ok": True, "key": key}


def _move_category_settings(settings: dict, old: str, new: str | None) -> None:
    """Carry what the books keep per category (its income account, whether it is a gift
    category) from ``old`` to ``new``, or drop it with None."""
    income_accounts = dict(settings.get(CATEGORY_INCOME_ACCOUNTS) or {})
    if old in income_accounts:
        code = income_accounts.pop(old)
        if new:
            income_accounts[new] = code
        settings[CATEGORY_INCOME_ACCOUNTS] = income_accounts
    gifts = list(settings.get(GIFT_CATEGORIES) or [])
    if old in gifts:
        settings[GIFT_CATEGORIES] = sorted({*(k for k in gifts if k != old), *([new] if new else [])})


@router.patch("/me/categories/{category_key}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Rename an item category, moving every item in it to the new name.")
async def rename_category(
    category_key: str,
    payload: dict,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Rename a category: its schema and display name, and every item in it, each item
    through its own item.updated event so the rename is in the ledger and survives a
    rebuild of the projections."""
    from celerp.events.engine import emit_event
    from celerp.models.projections import Projection
    new_name = str(payload.get("name") or "").strip()
    if not new_name:
        raise HTTPException(status_code=422, detail=t("settings.name_required"))
    new_key = _slugify_category(new_name)
    if not new_key:
        raise HTTPException(status_code=422, detail=t("company.err_name_no_letters"))
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings or {})
    cat_schemas = dict(settings.get("category_schemas") or {})
    if category_key not in cat_schemas:
        raise HTTPException(status_code=404, detail=t("company.err_category_not_found", name=category_key))
    if new_key == category_key:
        return {"ok": True, "items_updated": 0}
    if new_key in cat_schemas:
        raise HTTPException(status_code=409, detail=t("company.err_category_exists", name=new_name))
    # Rename schema key
    cat_schemas[new_key] = cat_schemas.pop(category_key)
    settings["category_schemas"] = cat_schemas
    display_names = dict(settings.get("category_display_names") or {})
    display_names[new_key] = new_name
    display_names.pop(category_key, None)
    settings["category_display_names"] = display_names
    _move_category_settings(settings, category_key, new_key)
    company.settings = settings
    rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        ).order_by(Projection.entity_id)
    )).scalars().all()
    moved = [row.entity_id for row in rows if str(row.state.get("category") or "") == category_key]
    for entity_id in moved:
        await emit_event(
            session, company_id=company_id, entity_id=entity_id, entity_type="item",
            event_type="item.updated",
            data={"fields_changed": {"category": {"old": category_key, "new": new_key}}},
            actor_id=user.id, location_id=None, source="category_rename",
            idempotency_key=str(uuid.uuid4()), metadata_={"reason": "category_rename"},
        )
    await session.commit()
    updated = len(moved)
    return {"ok": True, "items_updated": updated}


@router.delete("/me/categories/{category_key}", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Delete an item category.")
async def delete_category(
    category_key: str,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    from celerp.models.projections import Projection
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings or {})
    cat_schemas = dict(settings.get("category_schemas") or {})
    if category_key not in cat_schemas:
        raise HTTPException(status_code=404, detail=t("company.err_category_not_found", name=category_key))
    # Count items referencing this category
    rows = (await session.execute(
        select(Projection).where(
            Projection.company_id == company_id,
            Projection.entity_type == "item",
        )
    )).scalars().all()
    item_count = sum(1 for r in rows if str(r.state.get("category") or "") == category_key)
    if item_count > 0:
        raise HTTPException(
            status_code=409,
            detail={**catalog_refusal("company.err_category_in_use", count=item_count), "item_count": item_count},
        )
    cat_schemas.pop(category_key)
    settings["category_schemas"] = cat_schemas
    display_names = dict(settings.get("category_display_names") or {})
    display_names.pop(category_key, None)
    settings["category_display_names"] = display_names
    _move_category_settings(settings, category_key, None)
    company.settings = settings
    await session.commit()
    return {"ok": True}


class CategoryIncomeAccount(BaseModel):
    income_account: str | None = None


@router.get("/me/category-income-accounts", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show the revenue account each item category's sales are credited to.")
async def get_category_income_accounts(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    """The revenue account each category's sales are credited to, keyed by category; a
    category without one is absent and its items sell on the sales revenue account."""
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return dict(company.settings.get(CATEGORY_INCOME_ACCOUNTS) or {})


@router.put("/me/categories/{category_key}/income-account", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Set or clear the revenue account an item category's sales are credited to.")
async def set_category_income_account(
    category_key: str,
    payload: CategoryIncomeAccount,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set (or with null clear) the revenue account the category's items are sold on
    when an item names none of its own. Set-to-state: a repeat changes nothing."""
    from celerp.services.field_schema import all_category_schemas
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings or {})
    if category_key not in all_category_schemas(settings):
        raise HTTPException(status_code=404, detail=t("company.err_category_not_found", name=category_key))
    code = (payload.income_account or "").strip() or None
    if code is not None:
        await require_income_account(session, company_id, code)
    income_accounts = dict(settings.get(CATEGORY_INCOME_ACCOUNTS) or {})
    if income_accounts.get(category_key) != code:
        if code is None:
            income_accounts.pop(category_key, None)
        else:
            income_accounts[category_key] = code
        settings[CATEGORY_INCOME_ACCOUNTS] = income_accounts
        company.settings = settings
    await session.commit()
    return {"ok": True, "category": category_key, "income_account": code}



class CategoryGift(BaseModel):
    gift: bool


@router.put("/me/categories/{category_key}/gift", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Mark or unmark an item category as gifts whose sales never defer revenue.")
async def set_category_gift(
    category_key: str,
    payload: CategoryGift,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_accounting"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Mark (or unmark) the category as one whose items are gifts: their sales never defer
    revenue (celerp.services.recognition). Set-to-state: a repeat changes nothing."""
    from celerp.services.field_schema import all_category_schemas
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings or {})
    if category_key not in all_category_schemas(settings):
        raise HTTPException(status_code=404, detail=t("company.err_category_not_found", name=category_key))
    gifts = set(settings.get(GIFT_CATEGORIES) or ())
    if (category_key in gifts) != payload.gift:
        settings[GIFT_CATEGORIES] = sorted(gifts | {category_key} if payload.gift else gifts - {category_key})
        company.settings = settings
    await session.commit()
    return {"ok": True, "category": category_key, "gift": payload.gift}


@router.get("/me/column-prefs", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Read the signed-in user's column setup for each table.")
async def get_column_prefs(user=Depends(get_current_user), company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    """Return the signed-in user's column layouts, keyed by table name."""
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return (company.settings.get("column_prefs") or {}).get(str(user.id)) or {}


@router.patch("/me/column-prefs", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/general", "x-celerp-agent-any-role": True}, summary="Change the signed-in user's column setup for a table.")
async def patch_column_prefs(
    payload: ColumnPrefsPatch,
    user=Depends(get_current_user),
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Merge the signed-in user's column layouts: each user keeps their own, and any user (not
    admin-only) can save theirs. With keep_saved, a part already saved is kept, judged here
    under the company lock so a newer save can never be replaced by an older copy."""
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    every_user = dict(settings.get("column_prefs") or {})
    mine = dict(every_user.get(str(user.id)) or {})
    for table, layout in payload.prefs.items():
        if layout is None:
            mine.pop(table, None)
        elif table in COLUMN_TABLES or _DOC_LINES_TABLE.fullmatch(table):
            given, saved = layout.model_dump(exclude_none=True), mine.get(table, {})
            mine[table] = {**given, **saved} if payload.keep_saved else {**saved, **given}
        else:
            raise refused(422, "settings.err_column_table_unknown", table=table)
    if len(mine) > MAX_COLUMN_TABLES:
        raise refused(422, "settings.err_column_tables_full", limit=MAX_COLUMN_TABLES,
                      button=catalog_refusal("btn.reset_columns"))
    every_user[str(user.id)] = mine
    settings["column_prefs"] = every_user
    company.settings = settings
    await session.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Tax rates
# ---------------------------------------------------------------------------

_TAX_LISTS = {"sales": sales_taxes, "purchase": purchasing_taxes}


async def _save_tax_list(session: AsyncSession, company_id, user_id, side: str, payload: TaxRatesPatch) -> None:
    """Save the company's ``side`` tax list as one whole list, edited from the list whose
    fingerprint the payload carries. Refused: a list changed since (409), an id this list does
    not hold (422), an account not open for posting in the chart (422), removing a code an item
    or a draft line still carries (409, with the filtered item list), anything with_taxes
    refuses (422), and a code whose posting role has no account and cannot get one
    (map_tax_roles, 422)."""
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    current = _TAX_LISTS[side](company.settings)
    if list_fingerprint(current) != payload.fingerprint:
        raise HTTPException(status_code=409, detail=catalog_refusal("company.err_taxes_stale"))
    rows = [code.model_dump(mode="json") for code in payload.taxes]
    held = {row["id"] for row in current if row.get("id")}  # the generic list's rows carry none
    for row in rows:
        if row["id"] is not None and row["id"] not in held:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "company.err_tax_id_unknown", name=row["name"], id=row["id"], field="id"))
    await _require_tax_accounts(session, company_id, rows)
    await refuse_removing_used_codes(session, company_id, current, held - {row["id"] for row in rows})
    try:
        settings = with_taxes(dict(company.settings), side, rows)
    except TaxListRefused as exc:  # rows are valid codes already; the list as a whole may not be
        raise HTTPException(status_code=422, detail=refusal_detail(exc)) from exc
    company.settings = settings
    await map_tax_roles(session, company_id, settings, user_id)
    await reconcile_tax_seed_notices(session, company_id, settings)
    await session.commit()


async def _require_tax_accounts(session: AsyncSession, company_id, rows: list[dict]) -> None:
    """Every output_account and input_account a row names is an active account of the chart
    with no sub-accounts; nothing to check while the accounting module is not running."""
    named = [(row, field) for row in rows for field in ("output_account", "input_account") if row.get(field)]
    accounts = await lock_accounts(session, company_id, {row[field] for row, field in named})
    if accounts is None:
        return
    for row, field in named:
        account = accounts.get(row[field])
        if account is None or not account["is_active"] or account["has_children"]:
            raise HTTPException(status_code=422, detail=catalog_refusal(
                "company.err_tax_account", name=row["name"], code=row[field], field=field))


@router.get("/me/taxes", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the company's sales tax rates.")
async def get_taxes(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return sales_taxes(company.settings)


@router.get("/me/line-tax-component", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show which tax component a new line on a document to this contact takes by the country's region rules.")
async def get_line_tax_component(contact_id: str | None = None, doc_type: str | None = None,
                                 company_id=Depends(get_current_company_id),
                                 session: AsyncSession = Depends(get_session)) -> dict:
    """``{"component": ...}``: what line_tax_component gives (None: the company defaults), so the
    editor starts a new line as the server does."""
    settings = await current_settings(session, company_id)
    return {"component": await line_tax_component(session, company_id, settings, contact_id, doc_type)}


@router.patch("/me/taxes", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/sales"}, summary="Change the company's sales tax rates, such as adding a rate or changing its percentage.")
async def patch_taxes(
    payload: TaxRatesPatch,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _save_tax_list(session, company_id, user.id, "sales", payload)
    return {"ok": True}


@router.post("/me/taxes/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/sales", "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records"}, summary="Import a batch of sales tax rates from a spreadsheet.")
async def import_taxes_batch(
    payload: SettingsBatchImportRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    """Batch import tax rates into the sales tax list: a name already on the list (as
    tax_name_key compares it) is skipped, any other row is added with its rate as one version."""
    return await _import_tax_rows(session, company_id, user.id, "sales", payload)



async def _import_tax_rows(session: AsyncSession, company_id, user_id, side: str,
                           payload: SettingsBatchImportRequest) -> BatchImportResult:
    """Add the CSV rows to the company's ``side`` tax list through with_taxes: a name already
    held or earlier in the batch, as tax_name_key compares them, is skipped; a row with no name,
    a rate that is not a finite number or an unknown side is refused on its own; a list
    with_taxes refuses saves nothing and names why."""
    await locked_authority(session, company_id, user_id, ("manage_company_settings", "import_export_data"))
    company = await session.get(Company, company_id)
    res = BatchImportResult(created=0, skipped=0, errors=[])
    taxes = list(_TAX_LISTS[side](company.settings))
    names = {tax_name_key(tax["name"]) for tax in taxes}
    for i, r in enumerate(rec.data for rec in (payload.records or [])):
        name = str(r.get("name", "") or "").strip()
        if not tax_name_key(name):
            res.errors.append(row_refusal(row_n(i), catalog_refusal("settings.name_required")))
            continue
        if tax_name_key(name) in names:
            res.skipped += 1
            continue
        try:
            rate = float(r.get("rate"))
        except (TypeError, ValueError):
            rate = math.nan
        if not math.isfinite(rate):
            res.errors.append(row_refusal(name, catalog_refusal("settings.rate_must_be_a_number")))
            continue
        tax_type = str(r.get("tax_type", "both") or "both").strip() or "both"
        if tax_type not in TAX_TYPES:
            res.errors.append(record_refused(name, "invalid_tax_type", value=tax_type))
            continue
        taxes.append({"name": name, "rate": rate, "tax_type": tax_type, "is_default": row_flag(r.get("is_default", False)),
                      "description": str(r.get("description", "") or "").strip()})
        names.add(tax_name_key(name))
        res.created += 1
    try:
        settings = with_taxes(dict(company.settings), side, taxes)
    except ValueError as exc:
        res.errors.append(refusal_detail(exc))
        res.created = 0
        return res
    company.settings = settings
    await map_tax_roles(session, company_id, settings, user_id)
    await reconcile_tax_seed_notices(session, company_id, settings)
    await session.commit()
    return res


# ---------------------------------------------------------------------------
# Payment terms
# ---------------------------------------------------------------------------


@router.get("/me/payment-terms", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the company's sales payment terms, such as Net 30.")
async def get_payment_terms(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return company_payment_terms(company.settings)


@router.patch("/me/payment-terms", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/sales"}, summary="Change the company's sales payment terms, such as adding Net 45.")
async def patch_payment_terms(
    payload: PaymentTermsPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    settings["payment_terms"] = payload.terms
    company.settings = settings
    await session.commit()
    return {"ok": True}


@router.post("/me/payment-terms/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/sales", "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records"}, summary="Import a batch of sales payment terms from a spreadsheet.")
async def import_payment_terms_batch(
    payload: SettingsBatchImportRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    """Batch import payment terms into company.settings.payment_terms.

    Deterministic behavior:
    - Key: name
    - If name exists (case-insensitive): skipped
    - Else: created
    """
    await locked_authority(session, company_id, user.id, ("manage_company_settings", "import_export_data"))
    company = await session.get(Company, company_id)
    res = BatchImportResult(created=0, skipped=0, errors=[])

    settings = dict(company.settings)
    terms = list(company_payment_terms(settings))
    existing_names = {str(t.get("name", "")).strip().lower() for t in terms if t.get("name")}

    records = [rec.data for rec in (payload.records or [])]
    for i, r in enumerate(records):
        name = str(r.get("name", "") or "").strip()
        days_raw = r.get("days", None)
        description = str(r.get("description", "") or "").strip()

        if not name:
            res.errors.append(row_refusal(row_n(i), catalog_refusal("settings.name_required")))
            continue

        key = name.lower()
        if key in existing_names:
            res.skipped += 1
            continue

        try:
            days = int(days_raw)
        except Exception:
            res.errors.append(row_refusal(name, catalog_refusal("error.days_must_be_number")))
            continue

        terms.append({"name": name, "days": days, "description": description})
        existing_names.add(key)
        res.created += 1

    settings["payment_terms"] = terms
    company.settings = settings
    await session.commit()
    return res


# ---------------------------------------------------------------------------
# Contact tags vocabulary
# ---------------------------------------------------------------------------


@router.get("/me/contact-tags", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the tags the company uses to group contacts.")
async def get_contact_tags(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return company.settings.get("contact_tags") or []


@router.patch("/me/contact-tags", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/contacts"}, summary="Change the tags the company uses to group contacts.")
async def patch_contact_tags(
    payload: ContactTagsPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    settings["contact_tags"] = payload.tags
    company.settings = settings
    await session.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Contact defaults
# ---------------------------------------------------------------------------


@router.get("/me/contact-defaults", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Read the defaults new contacts get, such as their currency and payment terms.")
async def get_contact_defaults(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> dict:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return company.settings.get("contact_defaults") or {}


@router.patch("/me/contact-defaults", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/contacts"}, summary="Change the defaults new contacts get, such as their currency and payment terms.")
async def patch_contact_defaults(
    payload: ContactDefaultsPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    settings["contact_defaults"] = payload.defaults
    company.settings = settings
    await session.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Terms & Conditions templates
# ---------------------------------------------------------------------------

@router.get("/me/terms-conditions", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Read the terms and conditions printed on the company's documents.")
async def get_terms_conditions(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    # The normalised templates are what an edit saves back (PATCH); a read never saves them.
    return terms_templates(company.settings)


@router.patch("/me/terms-conditions", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/sales"}, summary="Change the terms and conditions printed on the company's documents.")
async def patch_terms_conditions(
    payload: TermsConditionsPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    settings["terms_conditions"] = [t for t in payload.templates]
    company.settings = settings
    await session.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Purchasing taxes & payment terms (independent copies, read from sales until saved)
# ---------------------------------------------------------------------------

def _purchasing_list(settings: dict, key: str, sales_key: str, default: list[dict]) -> list[dict]:
    """Purchasing data as stored, else a copy of the sales data while purchasing was
    never saved. Reading never writes; only PATCH and import store purchasing data."""
    existing = settings.get(key)
    if existing is not None:
        return existing
    return copy.deepcopy(configured(settings, sales_key, default))


@router.get("/me/purchasing-taxes", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the company's purchase tax rates.")
async def get_purchasing_taxes(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return purchasing_taxes(company.settings)


@router.patch("/me/purchasing-taxes", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/purchasing"}, summary="Change the company's purchase tax rates.")
async def patch_purchasing_taxes(
    payload: TaxRatesPatch,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    await _save_tax_list(session, company_id, user.id, "purchase", payload)
    return {"ok": True}


@router.post("/me/purchasing-taxes/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/purchasing", "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records"}, summary="Import a batch of purchase tax rates from a spreadsheet.")
async def import_purchasing_taxes_batch(
    payload: SettingsBatchImportRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    return await _import_tax_rows(session, company_id, user.id, "purchase", payload)


@router.get("/me/purchasing-payment-terms", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the payment terms the company uses with its vendors.")
async def get_purchasing_payment_terms(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return _purchasing_list(company.settings, "purchasing_payment_terms", "payment_terms", DEFAULT_PAYMENT_TERMS)


@router.patch("/me/purchasing-payment-terms", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/purchasing"}, summary="Change the payment terms the company uses with its vendors.")
async def patch_purchasing_payment_terms(
    payload: PaymentTermsPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    settings["purchasing_payment_terms"] = payload.terms
    company.settings = settings
    await session.commit()
    return {"ok": True}


@router.post("/me/purchasing-payment-terms/import/batch", response_model=BatchImportResult, openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/purchasing", "x-celerp-agent-key": "records[].idempotency_key", "x-celerp-agent-selection": "records"}, summary="Import a batch of vendor payment terms from a spreadsheet.")
async def import_purchasing_payment_terms_batch(
    payload: SettingsBatchImportRequest,
    company_id=Depends(get_current_company_id),
    user=Depends(get_current_user),
    _: None = require_permission("manage_company_settings"),
    __: None = require_permission("import_export_data"),
    session: AsyncSession = Depends(get_session),
) -> BatchImportResult:
    await locked_authority(session, company_id, user.id, ("manage_company_settings", "import_export_data"))
    company = await session.get(Company, company_id)
    res = BatchImportResult(created=0, skipped=0, errors=[])
    terms = list(_purchasing_list(company.settings, "purchasing_payment_terms", "payment_terms", DEFAULT_PAYMENT_TERMS))
    existing_names = {str(t.get("name", "")).strip().lower() for t in terms if t.get("name")}
    for i, r in enumerate(rec.data for rec in (payload.records or [])):
        name = str(r.get("name", "") or "").strip()
        if not name:
            res.errors.append(row_refusal(row_n(i), catalog_refusal("settings.name_required")))
            continue
        if name.lower() in existing_names:
            res.skipped += 1
            continue
        try:
            days = int(r.get("days", None))
        except Exception:
            res.errors.append(row_refusal(name, catalog_refusal("error.days_must_be_number")))
            continue
        terms.append({"name": name, "days": days, "description": str(r.get("description", "") or "").strip()})
        existing_names.add(name.lower())
        res.created += 1
    settings = dict(company.settings)
    settings["purchasing_payment_terms"] = terms
    company.settings = settings
    await session.commit()
    return res


# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------

import re as _re

from celerp.services.units import check_units_change, settings_units

_UNIT_NAME_RE = _re.compile(r"^[a-z0-9_]+$")


_VALID_UNIT_TYPES: frozenset[str] = frozenset({"weight", "pieces", "quantity"})


def _validate_units(units: list[UnitRecord]) -> None:
    seen: set[str] = set()
    for u in units:
        if not _UNIT_NAME_RE.match(u.name):
            raise HTTPException(status_code=422, detail=t("company.err_unit_name", name=u.name))
        if not (0 <= u.decimals <= 6):
            raise HTTPException(status_code=422, detail=t("company.err_unit_decimals", name=u.name))
        if u.unit_type not in _VALID_UNIT_TYPES:
            raise HTTPException(status_code=422, detail=t("company.err_unit_name_type_must_one_valid", name=u.name, valid_unit_types=', '.join(sorted(_VALID_UNIT_TYPES))))
        if u.name in seen:
            raise HTTPException(status_code=422, detail=t("company.err_unit_duplicate", name=u.name))
        seen.add(u.name)


@router.get("/me/units", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="List the units of measure the company uses, such as pieces, kilograms or boxes.")
async def get_units(company_id=Depends(get_current_company_id), session: AsyncSession = Depends(get_session)) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return settings_units(company.settings)


@router.put("/me/units", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Replace the list of units of measure the company uses.")
async def put_units(
    payload: UnitsPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    _validate_units(payload.units)
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    new_units = [u.model_dump() for u in payload.units]
    await check_units_change(session, company_id, settings_units(settings), settings_units({"units": new_units}))
    settings["units"] = new_units
    company.settings = settings
    await session.commit()
    return settings["units"]


# ── Module management ──────────────────────────────────────────────────────────

@router.get("/me/modules", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True, "x-celerp-agent-result-permissions": ["manage_company_settings"]}, summary="List the installed modules and whether each is turned on for this company.")
async def list_modules(
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    """List all installed modules with their enabled state.

    Returns installed modules from the module directory, annotated with whether
    each is currently enabled in company settings. Loaded (runtime) modules are
    also flagged as running=True.
    """
    import asyncio
    import os
    from datetime import datetime, timezone
    from pathlib import Path
    from celerp.modules.loader import (
        first_party_names, is_core_folded, is_first_party, is_running, load_errors,
        loaded_modules, read_manifest_metadata,
    )
    from celerp.modules.meta import read_meta
    from celerp.modules.pack_admission import refusal as pack_refusal
    from celerp.modules.registry import company_modules, dependents

    company = await session.get(Company, company_id)
    settings_dict: dict = company.settings or {} if company else {}
    enabled_names = company_modules(settings_dict)
    needed_by = dependents(settings_dict)
    loaded_by_name: dict[str, dict] = {m["name"]: m for m in loaded_modules()}
    load_errs = load_errors()
    module_dir_raw = os.environ.get("MODULE_DIR", "")

    def _scan_modules() -> list[dict]:
        results: list[dict] = []
        seen: set[str] = set()
        lock_names = first_party_names()
        for d_str in module_dir_raw.split(","):
            d_str = d_str.strip()
            if not d_str:
                continue
            d = Path(d_str)
            if not d.exists():
                continue
            for pkg_path in sorted(d.iterdir()):
                # Skip the importer's transient landing/deletion dirs
                # (.<name>.incoming-* / .<name>.deleting-*) and any other
                # dot-prefixed entry - they are never installed modules.
                if pkg_path.name.startswith("."):
                    continue
                if not pkg_path.is_dir() or not (pkg_path / "__init__.py").exists():
                    continue
                pkg_name = pkg_path.name
                if pkg_name in seen:
                    continue
                seen.add(pkg_name)
                loaded = loaded_by_name.get(pkg_name)
                manifest_source = loaded or read_manifest_metadata(pkg_path)
                # Provenance and install time drive the source shield and the
                # newest-imported-first ordering. A default never carries an
                # install time (the desktop app re-seeds them on every version
                # bump). A non-default folder with no recorded install time (a
                # pre-existing import) falls back to its folder ctime so ordering
                # still has something to sort on.
                is_default = is_first_party(pkg_path)
                if is_default:
                    source = "default"
                    installed_at = None
                else:
                    meta = read_meta(pkg_path)
                    source = meta.get("source", "sideloaded")
                    installed_at = meta.get("installed_at")
                    if installed_at is None:
                        ctime = pkg_path.stat().st_ctime
                        installed_at = datetime.fromtimestamp(
                            ctime, tz=timezone.utc).isoformat()
                results.append({
                    "name": pkg_name,
                    "label": manifest_source.get("display_name") or manifest_source.get("label") or pkg_name,
                    "version": manifest_source.get("version", "unknown"),
                    "description": manifest_source.get("description", ""),
                    "author": manifest_source.get("author", ""),
                    "depends_on": list(v) if isinstance(v := manifest_source.get("depends_on"), list) else [],
                    # The module's owned table prefix, surfaced so the UI can
                    # gate the irreversible Purge action on a module that owns
                    # tables. None when the manifest declares none.
                    "table_prefix": manifest_source.get("table_prefix") or None,
                    # A module built into Celerp is on for every company.
                    "enabled": pkg_name in enabled_names or is_core_folded(pkg_name),
                    # The modules this company uses that need it: Turn off waits for them.
                    "needed_by": needed_by.get(pkg_name, []),
                    # Core-folded modules (ai/backup/connectors) are wired at app
                    # construction, never in loaded_by_name - is_running() counts them.
                    "running": is_running(pkg_name),
                    # Why an enabled module is not running (import error, missing
                    # dependency, license) - the UI shows this instead of silence.
                    "load_error": load_errs.get(pkg_name),
                    # Why a running module fills no slot: it needs pack tags or a pack
                    # version no loaded country pack has.
                    "pack_refusal": pack_refusal(loaded) if loaded else None,
                    # First-party bundled modules cannot be removed from the UI.
                    "is_default": is_default,
                    # A demoted default: named in the committed lock but its
                    # content no longer matches. A per-render fact (no state
                    # carried between scans), so the UI notice can never fire
                    # from anything but a genuine content mismatch.
                    "demoted": (not is_default) and pkg_name in lock_names,
                    # Where the module came from, and when it landed.
                    "source": source,
                    "installed_at": installed_at,
                })
        return results

    modules = await asyncio.to_thread(_scan_modules)
    # The work an enabled module would leave open, shown beside its Turn off to whoever
    # may turn it off.
    from celerp.services.permissions import role_has_permission
    from celerp.services.turn_off_preflight import outstanding
    if not role_has_permission(settings_dict, role, "manage_company_settings"):
        return modules
    # A newer version stored until every approved taxpayer authorizes it, with the names of
    # those who have not yet.
    from celerp.compliance import records
    from celerp.modules import importer
    waiting = await asyncio.to_thread(importer.candidates)
    for m in modules:
        if version := waiting.get(m["name"]):
            m["candidate"] = {"version": version, "waiting": await records.waiting(
                session, m["name"], version, await asyncio.to_thread(importer.candidate_digest, m["name"]))}
        if m["enabled"]:
            try:
                m["turn_off"] = await outstanding(session, company_id, m["name"])
            except Exception:
                logger.exception("Turn-off preflight failed for %s", m["name"])
                m["turn_off"] = {"failed": True}
    return modules


@router.post("/me/modules/{module_name}/enable", dependencies=[require_permission("manage_company_settings")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Turn a module on for this company, together with the modules it needs.")
async def enable_module(
    module_name: str,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Turn a module on for this company, with the modules it needs. Refused
    for a name that is not an installed module."""
    from celerp.modules.boundary import take_company_locks
    from celerp.modules.registry import (
        commit_with_load_set, enable_for_company, get_enabled, hold_module_state, is_installed, restart_needed,
    )

    await hold_module_state(session)
    if not is_installed(module_name):
        raise HTTPException(status_code=404, detail=t("company.err_module_not_found"))
    [company] = await take_company_locks(session, lambda: locked_company(session, company_id))
    if not company:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    previous_settings = dict(company.settings or {})
    company.settings, also_enabled = enable_for_company(company.settings, module_name)
    if "celerp-accounting" in (module_name, *also_enabled):
        from celerp.services.lot_origin import place_company_stock

        await session.flush()
        await place_company_stock(session, company_id)  # its books are kept from now on
    await commit_with_load_set(session, activated=[(company, previous_settings)])
    return {
        "ok": True, "name": module_name, "enabled": True,
        "also_enabled": also_enabled,
        "restart_required": restart_needed([module_name, *also_enabled]),
        "enabled_modules": sorted(get_enabled(company.settings)),
    }


@router.post("/me/modules/{module_name}/disable", dependencies=[require_permission("manage_company_settings")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Turn a module off for this company.")
async def disable_module(
    module_name: str,
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Turn a module off for this company. Other companies keep using it. Refused for a
    module built into Celerp, which is always on, and for a name that is neither installed
    nor on."""
    from celerp.accounting_roles import refusal
    from celerp.modules.boundary import refused_past_lock_timeout, settle_module_use, take_company_locks
    from celerp.modules.loader import is_core_folded, module_label
    from celerp.modules.registry import (
        ModuleStillNeeded, commit_with_load_set, disable_for_company, get_enabled,
        hold_company_modules, hold_module_gate, hold_module_state, is_installed,
    )
    from celerp.services.turn_off_preflight import outstanding

    if is_core_folded(module_name):
        raise HTTPException(status_code=409, detail=(
            t("company.err_module_label_part_celerp_always", module_label=module_label(module_name))))

    # Each wait is bounded, so the answer always comes within the UI's wait
    # (api_client.disable_module): turned off, or a 409 that says to try again.
    label = module_label(module_name)
    changing = HTTPException(status_code=409, detail=refusal(
        "modules.change_busy",
        f"Another change to modules is in progress, so the {label} module was not turned off. "
        "Try again in a minute.", module=label))
    with refused_past_lock_timeout(lambda: changing):
        await hold_module_gate(session, company_id, module_name)
    await settle_module_use(company_id, module_name)
    with refused_past_lock_timeout(lambda: changing):
        await hold_module_state(session, bounded=True)
    _, company = await take_company_locks(
        session, lambda: hold_company_modules(session, company_id), lambda: locked_company(session, company_id))
    if not company:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    if not is_installed(module_name) and module_name not in get_enabled(company.settings):
        raise HTTPException(status_code=404, detail=t("company.err_module_not_found"))
    blocking = (await outstanding(session, company_id, module_name))["blocking"]
    if blocking:
        raise HTTPException(status_code=409, detail=t(
            "modules.turn_off_blocked", module=module_label(module_name),
            items="; ".join(item["label"] for item in blocking)))
    try:
        company.settings = disable_for_company(company.settings, module_name)
    except ModuleStillNeeded as exc:
        raise HTTPException(status_code=409, detail=(
            t("company.err_value_needs_module_turn_off_first", value=', '.join((module_label(n) for n in exc.needed_by)))))
    await commit_with_load_set(session, activated=[])
    return {
        "ok": True, "name": module_name, "enabled": False, "restart_required": False,
        "enabled_modules": sorted(get_enabled(company.settings)),
    }


async def _refuse_while_in_use(session: AsyncSession, module_name: str, action: str) -> None:
    """409 while any company uses the module or it is still running."""
    from celerp.accounting_roles import refusal
    from celerp.modules.loader import is_running
    from celerp.modules.registry import load_set
    if module_name in await load_set(session) or is_running(module_name):
        raise HTTPException(
            status_code=409,
            detail=refusal(
                "company.module_still_in_use",
                f"A company still uses this module, or it is still running. "
                f"Turn it off in every company and restart before {action}.",
                action=action))


@router.post("/me/modules/{module_name}/delete", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Delete the folder of an added module no company uses, so its package can be added again later.")
async def delete_module(
    module_name: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Delete a non-default module no company uses, freeing its name for re-import.
    Installation owner only.

    Refused for default modules (bundled, undeletable) and for any module a
    company still uses or that is still running. Removing the folder frees the name so the same package can be imported
    again later.
    """
    import asyncio
    from celerp.modules.importer import ModuleImportError, remove_module_dir
    from celerp.modules.loader import is_first_party, resolve_module_path
    from celerp.modules.registry import hold_module_state

    await hold_module_state(session)
    pkg_path = resolve_module_path(module_name)
    if pkg_path is None:
        raise HTTPException(status_code=404, detail=t("company.err_module_not_found"))
    # A default is identified by content (its digest matches the committed lock),
    # never by name - so a demoted look-alike can be deleted, and no impostor named
    # after a default is shielded from deletion.
    if is_first_party(pkg_path):
        raise HTTPException(status_code=409, detail=t("company.err_module_default"))
    await _refuse_while_in_use(session, module_name, "deleting it")

    try:
        await asyncio.to_thread(remove_module_dir, module_name)
    except ModuleImportError as exc:
        raise HTTPException(status_code=404, detail=refusal_detail(exc))
    await session.commit()

    return {"ok": True, "name": module_name}


async def _module_tables_with_row_counts(session: AsyncSession, prefix: str) -> list[dict]:
    """Live tables carrying *prefix*, each with an exact row count.

    Where the purge derives its table set from, server-side from the manifest
    prefix rather than any client input, so the tables that get dropped are
    exactly the ones the prefix owns. An empty prefix matches nothing.
    """
    from sqlalchemy import func, inspect as sa_inspect, select as sa_select, table as sa_table

    if not prefix:
        return []

    def _names(sync_session) -> list[str]:
        return sorted(
            t for t in sa_inspect(sync_session.connection()).get_table_names()
            if t.startswith(prefix))

    names = await session.run_sync(_names)
    tables: list[dict] = []
    for name in names:
        count = (await session.execute(
            sa_select(func.count()).select_from(sa_table(name)))).scalar_one()
        tables.append({"name": name, "rows": count})
    return tables


def _drop_module_tables(sync_session, names: list[str]) -> None:
    """Drop *names* with quoted identifiers: one multi-table DROP on Postgres
    (atomic, no CASCADE) and sequential single drops elsewhere (SQLite has no
    multi-table DROP). A dependent object outside the set makes Postgres fail the
    whole statement, which is the intended all-or-nothing behavior."""
    from sqlalchemy import text

    conn = sync_session.connection()
    quote = conn.dialect.identifier_preparer.quote
    quoted = [quote(n) for n in names]
    if conn.dialect.name == "postgresql":
        conn.execute(text("DROP TABLE " + ", ".join(quoted)))
    else:
        for q in quoted:
            conn.execute(text("DROP TABLE " + q))


def _is_fk_dependency_error(exc: Exception) -> bool:
    """True when a DROP was refused because an object outside the drop set still
    depends on a table in it (Postgres SQLSTATE 2BP01), so the caller can explain
    the refusal in plain words instead of leaking SQL."""
    return sqlstate(exc) == "2BP01" or "depend" in str(exc).lower()


@router.post("/me/modules/{module_name}/purge-data", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Permanently drop every table of a module no company uses.")
async def purge_module_data(
    module_name: str,
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Drop every table carrying the module's declared prefix, in one transaction. Installation owner only.

    Refused while any company uses the module or it is still running: its data
    must be quiet before it is dropped. Takes the schema key (lock_schema) first, as
    every holder of it does, and holds it until the drop commits, so it waits for, or is
    refused during, a company backup or restore (which holds the module state for its
    whole run), before it waits for the module state. The drop list is read from the manifest prefix at the time of the
    drop, not from the preview. A module with no matching tables is a clean
    no-op success. A table outside the module still depending on one of these
    tables blocks the whole drop, which rolls back with a plain explanation.
    Deleting the module folder is a separate action and does not touch these tables.
    """
    from sqlalchemy.exc import DBAPIError

    from celerp.db import lock_schema, sqlstate
    from celerp.modules.loader import read_manifest, resolve_module_path
    from celerp.modules.registry import hold_module_state

    try:
        await lock_schema(session)
    except DBAPIError as exc:
        if sqlstate(exc) != "55P03":
            raise
        raise HTTPException(status_code=409, detail=t("company.err_purge_copy_running")) from None
    await hold_module_state(session)
    pkg_path = resolve_module_path(module_name)
    if pkg_path is None:
        raise HTTPException(status_code=404, detail=t("company.err_module_not_found"))
    await _refuse_while_in_use(session, module_name, "purging its data")

    prefix = (read_manifest(pkg_path) or {}).get("table_prefix") or ""
    if prefix:
        # Re-checked here: a module copied in by hand never passed the install check.
        from celerp.modules.importer import table_prefix_problem
        problem = table_prefix_problem(module_name, prefix)
        if problem:
            from celerp.accounting_roles import refusal
            raise HTTPException(status_code=409, detail=refusal(
                "company.purge_blocked",
                f"Could not purge: {problem} Nothing was deleted.", problem=problem))
    tables = await _module_tables_with_row_counts(session, prefix)
    names = [t["name"] for t in tables]
    if not names:
        return {"ok": True, "name": module_name, "dropped": []}

    try:
        async with session.begin_nested():
            await session.run_sync(_drop_module_tables, names)
        await session.commit()
    except Exception as exc:
        if _is_fk_dependency_error(exc):
            raise HTTPException(
                status_code=409,
                detail=t("company.err_purge_dependency"))
        logger.exception("module purge failed for %s", module_name)
        raise HTTPException(status_code=409, detail=t("company.err_purge_failed"))
    return {"ok": True, "name": module_name, "dropped": names}


class _ImportPathBody(BaseModel):
    path: str


@router.post("/me/modules/import", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Add a module from an uploaded .zip package; it stays off until turned on.")
async def import_module_upload(
    request: Request,
    file: UploadFile = File(...),
    source: str = Form("sideloaded"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Install a module package from an uploaded .zip archive. Installation owner only.

    Validation and installation share one code path with every other way a
    module package arrives (celerp.modules.importer), so the security posture
    cannot drift between surfaces. The module lands DISABLED; enabling and
    restarting are separate, deliberate steps in the modules UI.

    `source` records provenance in the module's sidecar (defaults to a plain
    sideload); the community-import surface passes "community".
    """
    from celerp.compliance import gate
    from celerp.modules.importer import (
        MAX_ARCHIVE_BYTES, ModuleImportError, install_from_zip,
    )
    from celerp.modules.meta import IMPORT_SOURCES

    if source not in IMPORT_SOURCES:
        raise HTTPException(status_code=422, detail=t("company.err_unknown_module_source"))
    # Reject on the declared length before reading, then read with a hard cap so
    # an oversize (or lying-Content-Length) body cannot be buffered whole in RAM.
    clen = request.headers.get("content-length")
    if clen and clen.isdigit() and int(clen) > MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail=t("module_import.too_large"))
    data = await file.read(MAX_ARCHIVE_BYTES + 1)
    if len(data) > MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail=t("module_import.too_large"))
    try:
        info = await gate.install(session, install_from_zip, data, source=source)
    except ModuleImportError as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc))
    return {"ok": True, **info}


@router.post("/me/modules/import-path", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Add a module from a folder on this computer; it stays off until turned on.")
async def import_module_from_path(body: _ImportPathBody, session: AsyncSession = Depends(get_session)) -> dict:
    """Install a module from a local folder path (desktop folder picker). Installation owner only.

    The API runs on the user's own machine in desktop mode, so a path is the
    natural handoff from the native folder picker. Same importer core as the
    zip upload.
    """
    from celerp.compliance import gate
    from celerp.modules.importer import ModuleImportError, install_from_folder

    try:
        info = await gate.install(session, install_from_folder, body.path)
    except ModuleImportError as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc))
    return {"ok": True, **info}


def _json_dict(resp) -> dict:
    """The relay is a separately-deployed service that can drift in version; a
    hiccup can return a non-JSON or non-object body. Return its JSON only when it
    is actually a dict, else {} - so callers can .get() without an AttributeError
    turning a relay blip into a raw 500."""
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


async def _relay_creds() -> tuple[str, str]:
    """Return relay URL + short-lived JWT from the shared credential exchange."""
    import httpx
    from celerp.config import settings as _s
    from celerp.gateway.state import (
        RelayProtocolError, fetch_relay_bearer, relay_http_url)

    api_key = _s.gateway_token
    if not api_key:
        raise HTTPException(status_code=503, detail=t("error.connect_account_first"))
    relay_base = relay_http_url()
    try:
        async with httpx.AsyncClient(timeout=8.0) as c:
            token = await fetch_relay_bearer(c, api_key=api_key)
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail=t("error.relay_unreachable"))
    except RelayProtocolError:
        raise HTTPException(status_code=502, detail=t("error.relay_bad_reply"))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=t("error.relay_sign_in_failed")) from exc
    return relay_base, token


class _BuyBody(BaseModel):
    slug: str
    kind: str = "monthly"   # monthly | once
    custom_text: str | None = None   # buyer-language purchase disclosures for the Checkout page


@router.post("/me/modules/buy", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Get the checkout link to buy a paid module.")
async def buy_module(body: _BuyBody) -> dict:
    """Start a purchase: ask the relay for a Stripe Checkout URL for this module.
    The UI opens it in the browser, then polls the license. Installation owner only."""
    import httpx
    from celerp.gateway.state import cloud_refusal
    url, jwt = await _relay_creds()
    payload: dict = {"slug": body.slug, "kind": body.kind}
    if body.custom_text:
        payload["custom_text"] = body.custom_text
    async with httpx.AsyncClient(timeout=10.0) as c:
        r = await c.post(f"{url}/marketplace/checkout",
                         json=payload,
                         headers={"Authorization": f"Bearer {jwt}"})
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=cloud_refusal(r, "company.err_checkout_failed"))
    body_json = _json_dict(r)
    if not body_json:
        raise HTTPException(status_code=502, detail=t("company.err_checkout_bad_reply"))
    return body_json


@router.get("/me/modules/licenses", dependencies=[require_permission("manage_company_settings")], openapi_extra={"x-celerp-agent": True}, summary="List the paid modules this installation holds a license for.")
async def module_licenses() -> dict:
    """Slugs this instance holds an active license for (for buy/install CTAs)."""
    import httpx
    try:
        url, jwt = await _relay_creds()
    except HTTPException:
        return {"licensed": []}   # not signed in: nothing licensed, no error
    try:
        async with httpx.AsyncClient(timeout=6.0) as c:
            r = await c.get(f"{url}/marketplace/my-licenses",
                            headers={"Authorization": f"Bearer {jwt}"})
        items = r.json().get("items", []) if r.status_code == 200 else []
    except Exception:
        items = []
    licensed = [it.get("module_slug") for it in items
                if it.get("status") == "active" and it.get("module_slug")]
    return {"licensed": licensed}


class _MarketplaceDownloadBody(BaseModel):
    slug: str


class _MarketplaceInstallBody(BaseModel):
    ref: str


_INSTALL_FIELDS = ("token", "slug", "version", "is_official", "is_paid", "sha256")


def _install_answer(answer: dict, slug: str) -> dict | None:
    """The install answer's fields if each is present with a plain type and it names
    the requested module, else None. Any other field is dropped."""
    from celerp.modules.marketplace_stage import SHA256_RE

    if any(field not in answer for field in _INSTALL_FIELDS):
        return None
    token, version, sha256 = answer["token"], answer["version"], answer["sha256"]
    if (not isinstance(token, str) or not token
            or answer["slug"] != slug
            or not isinstance(version, str) or not version
            or not isinstance(answer["is_official"], bool)
            or not isinstance(answer["is_paid"], bool)
            or not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256)):
        return None
    return {field: answer[field] for field in _INSTALL_FIELDS}


@router.post("/me/modules/marketplace-download", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Download a module from the marketplace and check it, ready to add.")
async def marketplace_download(body: _MarketplaceDownloadBody) -> dict:
    """Stage a marketplace module for install: fetch it from the relay and hold
    the archive on disk, ready for a following Install. Installation owner only.

    A paid module needs an active license and a third-party module a passed
    security scan. Every Download requests a fresh one-time token, so after any
    failure (relay down, download interrupted) clicking Download again works. The
    package is staged only when its SHA-256 matches the install answer, under a
    new reference that Install takes; nothing is installed until then.
    """
    import asyncio
    import hashlib

    import httpx

    from celerp.gateway.state import cloud_refusal
    from celerp.modules import marketplace_stage
    from celerp.modules.importer import MAX_ARCHIVE_BYTES

    url, jwt = await _relay_creds()
    headers = {"Authorization": f"Bearer {jwt}"}
    try:
        async with httpx.AsyncClient(timeout=60.0) as c:
            # The install answer names the package: its slug, version, flags,
            # digest, and the token that downloads it.
            r = await c.post(f"{url}/marketplace/install",
                             json={"slug": body.slug}, headers=headers)
            if r.status_code != 200:
                raise HTTPException(
                    status_code=r.status_code,
                    detail=cloud_refusal(r, "company.err_download_refused"))
            answer = _install_answer(_json_dict(r), body.slug)
            if answer is None:
                raise HTTPException(status_code=502, detail=t("error.relay_bad_reply"))

            d = await c.get(f"{url}/marketplace/download/{answer['token']}")
            if d.status_code != 200:
                raise HTTPException(
                    status_code=502,
                    detail=cloud_refusal(d, "company.err_module_download_failed"))
            data = d.content
    except HTTPException:
        raise
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail=t("error.relay_unreachable"))

    if len(data) > MAX_ARCHIVE_BYTES:
        raise HTTPException(status_code=413, detail=t("company.err_download_too_large"))
    if hashlib.sha256(data).hexdigest() != answer["sha256"]:
        raise HTTPException(status_code=502, detail=t("company.err_download_mismatch"))

    ref = await asyncio.to_thread(
        marketplace_stage.write_stage, data, slug=answer["slug"], version=answer["version"],
        is_official=answer["is_official"], is_paid=answer["is_paid"], sha256=answer["sha256"])
    return {"ok": True, "ref": ref}


@router.post("/me/modules/marketplace-install", dependencies=[Depends(require_install_owner)], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/modules"}, summary="Add a downloaded marketplace module; it stays off until turned on.")
async def marketplace_install(body: _MarketplaceInstallBody, session: AsyncSession = Depends(get_session)) -> dict:
    """Install a staged marketplace module through the shared importer. Installation owner only.

    Takes the reference Download returned, rereads that stage and installs its
    package exactly like every other module package. The package must declare
    the slug and version it was staged with, or nothing lands. The module lands
    DISABLED; enabling and restarting are the same deliberate steps in the
    Installed tab that a community module uses - the two tabs behave the same way
    once the package is on disk. The stage is removed once installed and kept
    after a failure, so Install can be retried until it expires.
    """
    import asyncio

    from celerp.compliance import gate
    from celerp.modules import marketplace_stage
    from celerp.modules.importer import ModuleImportError, install_from_zip

    try:
        stage = await asyncio.to_thread(marketplace_stage.read_stage, body.ref)
    except ValueError:
        raise HTTPException(status_code=400, detail=t("module_import.stage_ref_invalid"))
    except marketplace_stage.StageGone:
        raise HTTPException(status_code=410, detail=t("module_import.stage_expired"))
    try:
        info = await gate.install(
            session, install_from_zip, stage.data, official=stage.is_official, premium=stage.is_paid,
            source="marketplace", expected=(stage.slug, stage.version))
    except ModuleImportError as exc:
        raise HTTPException(status_code=422, detail=refusal_detail(exc))

    if stage.is_official and not stage.is_paid:
        # Install is online by definition: keep the free verdict now, so the
        # module never needs the relay to load.
        from celerp.config import settings
        from celerp.modules.license import record_free_verdict
        record_free_verdict(stage.slug, settings.data_dir)

    await asyncio.to_thread(marketplace_stage.remove_stage, body.ref)
    return {"ok": True, **info}


class CompanyReset(BaseModel):
    company_name: str


@router.post("/me/reset", dependencies=[require_permission("manage_company_lifecycle")], openapi_extra=agent_excluded("company"))
async def reset_company(
    payload: CompanyReset,
    ctx: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Remove the current company: its records, settings, chart of accounts, attachments
    and memberships. Logins and other companies stay.

    The typed name must equal the company's name exactly. All or nothing: files go only
    after the commit. Returns a token pair for another of the caller's companies, or
    ``{"next": "start_company"}`` when this was their last one."""
    from celerp.credentials import issue_token_pair
    from celerp.connectors.ownership import lock_connector_maintenance
    from celerp.services import company_reset, payments
    from celerp.services.migrations import run_cleanup_task

    await lock_connector_maintenance(session)
    # A reset that waited for another to finish finds the company gone, not its role.
    if not await lock_company_for_deletion(session, ctx.company_id):
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    await locked_authority(session, ctx.company_id, ctx.user.id, ("manage_company_lifecycle",))
    company = await session.get(Company, ctx.company_id)
    closure = task_id = None

    async def next_session() -> dict | None:
        link = await first_usable_company_link(session, ctx.user.id, ctx.company_id)
        # The new session continues this one, so it cannot jump a concurrent sign-out.
        return None if link is None else await issue_token_pair(
            session, user=ctx.user, company_id=link.company_id,
            expected_snonce=ctx.snonce, commit=False,
        )
    try:
        try:
            done = await company_reset.reset(session, company, payload.company_name, next_session)
        except company_reset.ResetRefused as exc:
            closure = exc.closure
            if exc.__cause__ is not None and not isinstance(exc.__cause__, HTTPException):
                logger.error("Company reset failed: %s", type(exc.__cause__).__name__)
            raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
        closure, task_id = done.closure, done.task_id
        await session.commit()
        result = done.issued or {"next": "start_company"}
    except BaseException:
        await session.rollback()
        # Reopens the company's online payments, or closes them for good if the
        # deletion committed after all.
        await payments.settle_company_closure(closure)
        # A commit that landed but reported failure leaves the cleanup task behind;
        # one that did not land leaves none, and this finds nothing to do.
        if task_id is not None:
            session.expunge_all()
            await run_cleanup_task(session, task_id)
        raise
    await payments.settle_company_closure(closure)
    await payments.release_relinked()
    session.expunge_all()
    await run_cleanup_task(session, task_id)
    return result


@router.delete("/me", dependencies=[require_permission("manage_company_lifecycle")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/general"}, summary="Deactivate the company: its records are kept, members lose access and connectors are disconnected.")
async def deactivate_company(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Soft-delete the current company and disconnect its external connectors.

    Business records are preserved. Its connectors are disconnected so they
    can be connected again later.
    """
    import time as _time
    import re as _re2
    import sqlalchemy as sa
    from celerp.connectors.ownership import (
        PRODUCT_CHANNEL_PLATFORMS,
        RESET_STATUS_DEACTIVATED,
        lock_connector_maintenance,
        record_connector_reset,
    )
    from celerp.connectors.product_links import detach_product_links
    from celerp.connectors.remote_state import (
        ConnectorRemoteCleanupError,
        revoke_connector_remote_state,
    )
    from celerp.connectors.registry import service_name
    from celerp.models.connector_config import ConnectorConfig, OutboundQueue

    await lock_connector_maintenance(session)
    await lock_company(session, company_id)
    company = await session.get(Company, company_id, populate_existing=True)
    if not company:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    company_id_str = str(company_id)
    configs = list((await session.scalars(
        sa.select(ConnectorConfig)
        .where(ConnectorConfig.company_id == company_id_str)
        .with_for_update()
    )).all())
    # Product links become history before anything is revoked remotely, so a
    # failure here leaves the company and its connections untouched.
    for platform in PRODUCT_CHANNEL_PLATFORMS:
        try:
            await detach_product_links(session, company_id_str, platform)
        except HTTPException:
            await session.rollback()
            raise
        except Exception as exc:
            await session.rollback()
            raise HTTPException(
                status_code=503,
                detail=t("error.deactivate_disconnect_failed", service=service_name(platform)),
            ) from exc
    for config in configs:
        connector_name = config.connector
        webhook_ids = list(config.webhook_ids or [])
        try:
            await revoke_connector_remote_state(
                company_id_str,
                connector_name,
                webhook_ids=webhook_ids,
            )
        except ConnectorRemoteCleanupError as exc:
            await session.rollback()
            raise HTTPException(
                status_code=503,
                detail=t("error.deactivate_disconnect_failed", service=service_name(connector_name)),
            ) from exc

    company.is_active = False
    connectors = {config.connector for config in configs}
    connectors.update((await session.scalars(
        sa.select(OutboundQueue.connector).where(
            OutboundQueue.company_id == company_id_str
        )
    )).all())
    for connector in connectors:
        record_connector_reset(
            session, company_id_str, connector, status=RESET_STATUS_DEACTIVATED
        )
    await session.execute(
        sa.delete(OutboundQueue).where(
            OutboundQueue.company_id == company_id_str
        )
    )
    await session.execute(
        sa.delete(ConnectorConfig).where(
            ConnectorConfig.company_id == company_id_str
        )
    )
    # Free the slug so the user can re-create a company with the same name later.
    # Strip any previous deactivated suffix first (idempotent), then append new one.
    base_slug = _re2.sub(r"-deactivated-\d+$", "", company.slug)
    company.slug = f"{base_slug}-deactivated-{int(_time.time())}"
    await session.commit()
    return {"ok": True, "company_id": str(company_id), "is_active": False}


@router.post("/me/reactivate", dependencies=[require_permission("manage_company_lifecycle")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/general"}, summary="Reactivate the company after it was deactivated; disconnected connectors stay disconnected.")
async def reactivate_company(
    company_id=Depends(get_current_company_id),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Reactivate the session's company, if it was deactivated. Owner only.

    Connectors disconnected by the deactivation stay disconnected; their names
    are returned so the caller can prompt for an explicit reconnect."""
    try:
        done = await company_lifecycle.reactivate_company(session, company_id, user.id)
    except company_lifecycle.NotAnOwner as exc:
        raise HTTPException(status_code=403, detail=refusal_detail(exc)) from None
    return {
        "ok": True,
        "company_id": str(done.company_id),
        "is_active": True,
        "connectors_to_reconnect": done.connectors_to_reconnect,
    }


# ---------------------------------------------------------------------------
# Price lists
# ---------------------------------------------------------------------------

from celerp.services.pricing import (
    COST_PRICE_LIST_NAMES,
    DEFAULT_PRICE_LIST_NAME,
    is_derived,
    normalized_price_lists,
    price_config_error,
    price_lists_in,
)

class PriceListsPatch(BaseModel):
    price_lists: list[dict]
    # Set together with price_lists so renaming the base list stays consistent in one write.
    base_price_list: str | None = None


class PriceListNamePatch(BaseModel):
    name: str


@router.get("/me/price-lists", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True, "x-celerp-agent-result-permissions": ["view_inventory_costs"]}, summary="List the company's price lists, such as Retail and Wholesale.")
async def get_price_lists(
    company_id=Depends(get_current_company_id),
    role: str = Depends(get_current_role),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    price_lists = price_lists_in(company.settings)
    if not role_has_permission(company.settings, role, "view_inventory_costs"):
        # Without view_inventory_costs: no cost lists, and names/descriptions only. A
        # derived list's factor stays gated because price ÷ factor would reveal a
        # cost-based base.
        price_lists = [
            {"name": pl.get("name", ""), "description": pl.get("description", "")}
            for pl in price_lists
            if pl.get("name", "").lower() not in COST_PRICE_LIST_NAMES
        ]
    return price_lists


@router.patch("/me/price-lists", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Change the company's price lists, such as adding or renaming one.")
async def patch_price_lists(
    payload: PriceListsPatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    price_lists = normalized_price_lists(payload.price_lists)
    error = price_config_error(price_lists,
                               payload.base_price_list or settings.get("base_price_list"),
                               price_lists_in(settings))
    if error:
        raise HTTPException(status_code=422, detail=error)
    settings["price_lists"] = price_lists
    if payload.base_price_list is not None:
        settings["base_price_list"] = payload.base_price_list
    company.settings = settings
    await session.commit()
    return {"ok": True}


@router.get("/me/base-price-list", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show which price list other prices are calculated from.")
async def get_base_price_list(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> str:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return company.settings.get("base_price_list") or DEFAULT_PRICE_LIST_NAME


@router.patch("/me/base-price-list", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Choose which price list other prices are calculated from.")
async def patch_base_price_list(
    payload: PriceListNamePatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    price_lists = price_lists_in(settings)
    target = next((pl for pl in price_lists if pl.get("name") == payload.name), None)
    if target is None:
        raise HTTPException(status_code=422, detail=catalog_refusal("company.err_price_list_missing", name=payload.name))
    if is_derived(target):
        raise HTTPException(
            status_code=422,
            detail=catalog_refusal("company.err_price_list_derived", name=payload.name),
        )
    settings["base_price_list"] = payload.name
    company.settings = settings
    await session.commit()
    return {"ok": True}


@router.get("/me/default-price-list", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-any-role": True}, summary="Show which price list new documents use by default.")
async def get_default_price_list(
    company_id=Depends(get_current_company_id),
    session: AsyncSession = Depends(get_session),
) -> str:
    company = await session.get(Company, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    return company.settings.get("default_price_list") or DEFAULT_PRICE_LIST_NAME


@router.patch("/me/default-price-list", openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/inventory"}, summary="Choose which price list new documents use by default.")
async def patch_default_price_list(
    payload: PriceListNamePatch,
    company_id=Depends(get_current_company_id),
    _: None = require_permission("manage_company_settings"),
    session: AsyncSession = Depends(get_session),
) -> dict:
    company = await locked_company(session, company_id)
    if company is None:
        raise HTTPException(status_code=404, detail=t("error.company_unavailable"))
    settings = dict(company.settings)
    settings["default_price_list"] = payload.name
    company.settings = settings
    await session.commit()
    return {"ok": True}


class BusinessTypeIn(BaseModel):
    vertical: str


@router.post("/me/business-type", dependencies=[require_permission("manage_company_lifecycle")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/general"}, summary="Set the company's business type, which decides its default item fields and categories.")
async def set_company_business_type(
    payload: BusinessTypeIn,
    company_id=Depends(get_current_company_id),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Set the company's business type. The only way settings["vertical"] changes."""
    from celerp.services.business_type import UnknownBusinessType, set_business_type

    try:
        return await set_business_type(session, company_id, user.id, payload.vertical)
    except UnknownBusinessType:
        raise HTTPException(status_code=422, detail=t("company.err_unknown_business_type_vertical", vertical=f'{payload.vertical!r}'))


@router.post("/me/demo/reseed", dependencies=[require_permission("manage_company_lifecycle")], openapi_extra={"x-celerp-agent": True, "x-celerp-agent-check": "/settings/general"}, summary="Replace the untouched demo items with the demo set for the company's current business type.")
async def reseed_demo_items(
    company_id=Depends(get_current_company_id),
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict:
    """Replace the untouched demo items with the set for the company's current business type,
    and let modules add their own sample records (the demo_records slot).

    Real inventory and demo items the user edited or used are never removed. A module whose
    sample records failed is named in ``failed``, and ``ok`` is then false.
    """
    from celerp.modules.slots import fire_lifecycle
    from celerp.services.demo import replace_demo_items

    company = await locked_company(session, company_id)
    vertical = (company.settings or {}).get("vertical") if company else None
    counts = await replace_demo_items(session, company_id, user.id, vertical)
    failed = await fire_lifecycle("demo_records", session=session, company_id=company_id, user_id=user.id)
    await session.commit()
    return {"ok": not failed, "vertical": vertical, "failed": [module for module, _ in failed], **counts}
