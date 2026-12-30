# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import asyncio as _asyncio
import json as _json
import logging
from datetime import date, datetime, timezone as _tz
from urllib.parse import quote_plus as _quote_plus, urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse

import ui.api_client as api
from ui.security import attachment_sender, upload_sender_of
from ui.components.branding import sidebar_logos
from ui.components.icons import icon, import_icon
from ui.components.module_off import can_open
from ui.components.report_kit import date_params
from ui.api_client import APIError
from ui.components.attrs import hx_vals
from ui.components.pack_fields import add_pack_field_routes, pack_fields_card, pack_fields_state
from ui.components.shell import base_shell, info_tip, page_header, page_title, toast_header
from ui.components.list_page import filter_field, filter_panel, list_footer, list_page_header, list_toolbar
from ui.components.table import selection_view, search_bar, search_results, pagination, per_page_value, EMPTY, breadcrumbs, status_cards, empty_state_cta, not_set_mark, fmt_money, format_cell, format_value, add_new_option, data_table, column_manager, display_enum, doc_status_badge
from ui.components.notes import notes_tab as _shared_notes_tab, note_edit_form as _shared_note_edit_form
from ui.components.files import files_error, files_error_block, files_section as _shared_files_section, files_session_expired, linked_files, _DOCUMENT_TAGS
from celerp.services.doc_balance import doc_value, settled_on
from celerp.services.currencies import KNOWN_CURRENCY_CODES
from ui.components.currency import currency_combobox_td
from ui.components.phone import phone_input_td, phone_head_items as _phone_head_items
from ui.config import get_token as _token, get_role as _get_role
from celerp.services.permissions import role_has_permission
from ui.i18n import doc_ref_label, t, get_lang, lang_label, language_options
from ui.routes.reports import _date_filter_bar, _get_company, _parse_dates, _resolve_preset
from ui.components.encode import call, css_color, EVENT, html_response, inert_media_type, js_value, safe_url, THIS
from ui.components.table import editable_cell
from celerp.localization import applied_pack
from celerp.localization.identity import OTHER, default_scheme
from celerp.localization.subdivision import subdivision_label, subdivision_names
from ui.components.table import searchable_select
from celerp.localization.taxcodes import list_fingerprint
from celerp.services.money import money_total, to_decimal, to_float

logger = logging.getLogger(__name__)

_PER_PAGE = 50
_ADDRESS_FORM_FIELDS = ("address_type", "line1", "line2", "city", "state", "postal_code", "country", "subdivision", "attn")
_EDITABLE = {"name", "company_name", "website", "currency", "phone", "email", "billing_address", "shipping_address", "credit_limit", "payment_terms", "contact_type", "price_list", "document_language"}

# Contact table schemas - built from a shared base to stay DRY.
# Only show_in_table differs: customers surface credit_limit; vendors surface payment_terms.
# "label" holds a translation KEY, resolved to display text at render time in
# _contact_schema (never at import - the request language is not known here).
_CONTACT_SCHEMA_BASE = [
    {"key": "name",             "label": "th.name",                        "type": "text",  "editable": True,  "show_in_table": True},
    {"key": "company_name",     "label": "th.company",                     "type": "text",  "editable": True,  "show_in_table": True},
    {"key": "email",            "label": "th.email",                       "type": "text",  "editable": True,  "show_in_table": True},
    {"key": "phone",            "label": "th.phone",                       "type": "text",  "editable": True,  "show_in_table": True},
    {"key": "website",          "label": "contacts.field_website",         "type": "text",  "editable": True,  "show_in_table": False},
    {"key": "billing_address",  "label": "contacts.field_billing_address", "type": "text",  "editable": True,  "show_in_table": True},
    {"key": "shipping_address", "label": "contacts.field_shipping_address","type": "text",  "editable": True,  "show_in_table": False},
    {"key": "currency",         "label": "th.currency",                    "type": "text",  "editable": True,  "show_in_table": False},
    {"key": "credit_limit",     "label": "th.credit_limit",                "type": "money", "editable": True,  "show_in_table": False},
    {"key": "payment_terms",    "label": "label.payment_terms",            "type": "text",  "editable": True,  "show_in_table": False},
    {"key": "price_list",       "label": "th.price_list",                  "type": "text",  "editable": True,  "show_in_table": True},
    {"key": "tags",             "label": "page.tags",                      "type": "tags",  "editable": False, "show_in_table": True},
]

# The name a new contact starts with until someone types its real one, in the reader's language.
_PLACEHOLDER_KEYS = {"customer": "contacts.new_customer", "vendor": "contacts.new_vendor", "both": "contacts.new_both"}


def _placeholder_name(contact_type: str) -> str:
    return t(_PLACEHOLDER_KEYS[contact_type])


def _identity_read_only(contact: dict, company: dict) -> bool:
    return bool(contact.get("is_self")) and not role_has_permission(
        company.get("settings") or {}, api.role_from_company(company), "manage_company_settings")


def _contact_schema(contact_type: str) -> list[dict]:
    """Return contact schema with translated labels and show_in_table defaults
    appropriate for the contact_type. Runs at render time, so ``t()`` resolves each
    label key in the current request language."""
    extra_visible = {"credit_limit"} if contact_type == "customer" else {"payment_terms"}
    return [
        {**f, "label": t(f["label"]), "show_in_table": f["show_in_table"] or f["key"] in extra_visible}
        for f in _CONTACT_SCHEMA_BASE
    ]



# A contact's fields open for editing on one click; Esc cancels, blur or Enter saves.
def _contact_display_cell(contact_id: str, field: str, value, *, read_only: bool = False) -> FT:
    if field == "credit_limit":
        display = format_cell(value, "money")
    elif field == "contact_type":
        display = format_value(value, "badge", domain="contact_type")
    elif field == "price_list":
        display = str(value) if value and str(value).strip() else t("contacts.company_default")
    elif field == "document_language":
        display = lang_label(value) if value else t("contacts.company_default")
    else:
        display = str(value) if value and str(value).strip() else not_set_mark()
    if read_only:
        return Td(display)
    return Td(
        display,
        title=t("documents.click_to_edit"),
        hx_get=f"/contacts/{contact_id}/field/{field}/edit",
        hx_target="this", hx_swap="outerHTML", hx_trigger="click",
        cls="cell cell--clickable",
    )


def _contact_tags_section(contact: dict, vocabulary: list[dict] | None = None, *, read_only: bool = False) -> FT:
    """Tags section for contact detail page.

    After adding a tag the whole section is re-rendered via HTMX.
    keep typing tags without clicking.
    """
    contact_id = contact.get("entity_id") or contact.get("id") or ""
    tags = list(contact.get("tags") or [])
    vocab_map = {t["name"]: t for t in (vocabulary or []) if t.get("name")}
    tag_pills = []
    for tag in tags:
        v = vocab_map.get(tag)
        tag_color = css_color(v.get("color")) if v else None
        pill_style = f"background:{tag_color};color:#fff" if tag_color else ""
        tag_pills.append(
            Span(
                tag,
                (Button(
                    "×",
                    hx_post=f"/contacts/{contact_id}/tags/remove",
                    hx_vals=hx_vals({"tag": tag}),
                    hx_target="#contact-tags",
                    hx_swap="outerHTML",
                    cls="tag-remove",
                    title=t("contacts.remove_tag_title", tag=tag),
                ) if not read_only else ""),
                cls="tag-pill",
                style=pill_style,
            )
        )
    existing_set = set(tags)
    options = [t["name"] for t in (vocabulary or []) if t.get("name") and t["name"] not in existing_set]
    datalist = Datalist(*[Option(value=o) for o in options], id=f"tag-options-{contact_id}") if options else ""
    add_input = Form(
        Input(
            type="text", name="tag", placeholder=t("contacts.add_tag_placeholder"),
            cls="tag-add-input", autocomplete="off",
            list=f"tag-options-{contact_id}" if options else None,
        ),
        datalist,
        hx_post=f"/contacts/{contact_id}/tags/add",
        hx_target="#contact-tags",
        hx_swap="outerHTML",
        hx_trigger="submit, keydown[key=='Enter'] from:find input, blur from:find input delay:200ms",
    )
    return Div(
        H3(t("page.tags"), cls="section-title"),
        Div(*tag_pills, *([] if read_only else [add_input]), cls="tags-row"),
        cls="tags-section",
        id="contact-tags",
    )



def _collect_company_files(self_contact: dict, items: list[dict], docs: list[dict]) -> list[dict]:
    """Aggregate a read-only company-wide files view: the company's own documents (self-contact files),
    every inventory item's images, and every document's attachments. Each row keeps the right linked
    ref/url + download/action overrides so it still points back at its owning entity (reuses the same
    override shape as linked_files - DRY)."""
    seen: set[str] = set()
    out: list[dict] = []

    def _add(f: dict, ref: str, url: str, base: str) -> None:
        fid = f.get("id", "")
        if not fid or fid in seen:
            return
        seen.add(fid)
        row = {**f, "linked_ref": ref, "linked_url": url, "_no_delete": True}
        if base:
            row["_download_url"] = f"{base}/{fid}/download"
            row["_action_base_url"] = base
        out.append(row)

    for f in (self_contact.get("files") or []):
        _add(f, t("th.company"), "/finance/company-details", "")
    for it in items:
        iid = it.get("id") or it.get("entity_id") or ""
        ref = it.get("sku") or it.get("name") or t("th.item")
        for f in (it.get("files") or []):
            _add(f, t("contacts.file_source_item", ref=ref), f"/inventory/{iid}" if iid else "", f"/items/{iid}/files" if iid else "")
    for d in docs:
        did = d.get("id") or d.get("entity_id") or ""
        ref = d.get("ref_id") or d.get("doc_number") or t("contacts.doc_ref_fallback")
        for f in (d.get("files") or []):
            _add(f, t("contacts.file_source_doc", ref=ref), f"/docs/{did}" if did else "", f"/docs/{did}/files" if did else "")
    return out


def _files_section(contact: dict, contact_id: str, docs: list[dict] | None = None, *, read_only: bool = False, **kwargs) -> FT:
    """Wrapper - merges contact-own files with related doc files, then delegates to shared component."""
    merged = linked_files(contact.get("files", []), docs or [])
    return _shared_files_section("contact", contact_id,
                                 [{**f, "_no_delete": True} for f in merged] if read_only else merged,
                                 can_tag=not read_only, can_describe=not read_only,
                                 can_upload=not read_only, **kwargs)


async def _contact_docs(token: str, contact_id: str, company: dict | None = None) -> list[dict]:
    """The contact's documents, or none while the company cannot open Documents: its own
    files then list without the documents' attachments. A failed read raises APIError."""
    if not can_open(company if company is not None else await api.get_company(token), "celerp-docs"):
        return []
    resp = await api.list_contact_docs(token, contact_id, {"limit": 999})
    return resp.get("items", []) if isinstance(resp, dict) else resp


def _contact_info_card(
    c: dict, *, oob: bool = False, hide_fields: tuple = (),
    company_name_help: str = "", read_only: bool = False,
) -> FT:
    """Left-column contact info: click-to-edit fields. hide_fields drops rows that would be redundant in
    a given context (e.g. the Company Details page hides Currency - it's in the Settings card - and the
    Billing/Shipping text fields, which the dedicated two-column address book already covers)."""
    cid = c.get("entity_id") or c.get("id") or ""
    fields = [
        ("name", t("th.name")), ("company_name", t("th.company")), ("email", t("th.email")), ("phone", t("th.phone")),
        ("website", t("contacts.field_website")), ("billing_address", t("contacts.field_billing_address")),
        ("shipping_address", t("contacts.field_shipping_address")),
        ("currency", t("th.currency")),
    ]
    fields = [(k, lbl) for k, lbl in fields if k not in hide_fields]
    attrs = {"hx_swap_oob": "outerHTML:#contact-info-card"} if oob else {}
    def _label_cell(key: str, label: str) -> FT:
        help_tip = (
            info_tip(company_name_help)
            if key == "company_name" and company_name_help else None
        )
        return Td(label, help_tip, cls="detail-label")

    return Div(
        H3(t("page.contact_info"), cls="section-title"),
        Table(*[
            Tr(_label_cell(key, label), _contact_display_cell(cid, key, c.get(key), read_only=read_only))
            for key, label in fields
        ], cls="detail-table"),
        cls="detail-card section-card",
        id="contact-info-card",
        **attrs,
    )


def _settings_card(c: dict, *, read_only: bool = False) -> FT:
    """Right-column settings: price list, payment terms, credit limit, document language."""
    cid = c.get("entity_id") or c.get("id") or ""
    fields = [
        ("price_list", t("th.price_list")), ("payment_terms", t("label.payment_terms")), ("credit_limit", t("th.credit_limit")),
        ("document_language", t("label.document_language")),
    ]
    return Div(
        H3(t("page.settings"), cls="section-title"),
        Table(*[Tr(Td(label, cls="detail-label"), _contact_display_cell(cid, key, c.get(key), read_only=read_only)) for key, label in fields], cls="detail-table"),
        cls="detail-card section-card",
    )


# A tax number row's columns, each with its cell editor type.
_TAX_ID_FIELDS = {"scheme": "select", "number": "text", "label": "text", "valid_from": "date"}


def _scheme_labels(settings: dict) -> dict[str, str]:
    """Each kind of tax number the country pack lists, by its label, then Other."""
    return {**{s["scheme"]: s["label"] for s in applied_pack(settings).get("identity_schemes") or []},
            OTHER: t("tax_id.scheme_other")}


def _tax_id_cell(cid: str, idx: int, field: str, row: dict, settings: dict, message: str | None = None,
                 *, read_only: bool = False) -> FT:
    """One cell of a tax number row; the number carries the country check's message under it."""
    value = row.get(field)
    if field == "scheme":
        value = _scheme_labels(settings).get(value, value)
    shown = (str(value) if value not in (None, "") else EMPTY,
             *([Div(message, cls="form-hint")] if field == "number" and message else []))
    if read_only:
        return Td(*shown)
    return Td(*shown, title=t("documents.click_to_edit"), hx_get=f"/contacts/{cid}/tax-ids/{idx}/{field}/edit",
              hx_target="this", hx_swap="outerHTML", hx_trigger="click", cls="cell cell--clickable")


def _tax_id_editor(cid: str, idx: int, field: str, row: dict, settings: dict) -> FT:
    """The editor of one tax number cell; its save sends the fingerprint of the list shown."""
    base = f"/contacts/{cid}/tax-ids/{idx}/{field}"
    options = list(_scheme_labels(settings).items()) if field == "scheme" else None
    return editable_cell(f"{cid}-{idx}", field, row.get(field), cell_type=_TAX_ID_FIELDS[field], options=options,
                         searchable=field == "scheme", patch_url=base, restore_url=f"{base}/display",
                         aria_label=t(f"th.{'type' if field == 'scheme' else field}"),
                         include="#tax-ids-fingerprint")


def _tax_ids_section(contact: dict, settings: dict, *, read_only: bool = False, adding: bool = False) -> FT:
    """The contact's dated tax numbers, one click-to-edit row each. Contact detail and Company
    Details (the company's own contact) both show this one section. ``adding`` opens a new row
    whose number is being typed; it is saved with the country's default kind of number."""
    cid = contact.get("entity_id") or contact.get("id") or ""
    rows = contact.get("tax_ids") or []
    messages = contact.get("tax_id_messages") or []
    body = [
        Tr(*[_tax_id_cell(cid, i, f, row, settings, messages[i] if i < len(messages) else None, read_only=read_only)
             for f in _TAX_ID_FIELDS],
           Td("" if read_only else Button(
               t("btn.remove"), hx_post=f"/contacts/{cid}/tax-ids/{i}/remove", hx_include="#tax-ids-fingerprint",
               hx_target="#tax-ids-section", hx_swap="outerHTML", cls="btn btn--sm btn--secondary")))
        for i, row in enumerate(rows)
    ]
    if adding and not read_only:
        new = {"scheme": default_scheme(settings)}
        body.append(Tr(_tax_id_cell(cid, len(rows), "scheme", new, settings, read_only=True),
                       _tax_id_editor(cid, len(rows), "number", new, settings), Td(EMPTY), Td(EMPTY), Td("")))
    elif not rows:
        body.append(Tr(*[Td(EMPTY) for _ in _TAX_ID_FIELDS], Td("")))
    return Div(
        H3(t("contacts.tax_ids_title"), cls="section-title"),
        Input(type="hidden", id="tax-ids-fingerprint", name="fingerprint", value=list_fingerprint(rows)),
        Table(Thead(Tr(Th(t("th.type")), Th(t("th.number")), Th(t("th.label")), Th(t("th.valid_from")), Th(""))),
              Tbody(*body), cls="data-table"),
        "" if read_only or adding else Button(
            t("contacts.tax_ids_add"), hx_get=f"/contacts/{cid}/tax-ids/_section?adding=1",
            hx_target="#tax-ids-section", hx_swap="outerHTML", cls="btn btn--secondary btn--sm"),
        cls="detail-card section-card", id="tax-ids-section",
    )


async def _invoice_totals(token: str, contact_id: str, company: dict) -> dict[str, float | None]:
    """The contact's invoice money cards, from the document summary the invoice list's cards use,
    so each card shows the figure of the list card it opens, over the same invoices (issued, not
    draft or void) in the company currency: ``invoiced`` (All issued) and ``paid`` (every payment
    on those invoices, part payments included) over this fiscal year to date, ``outstanding``
    (Awaiting payment) what the invoices awaiting payment still owe. Each is None when the summary could not be
    read; an ended session (401) is raised, so the page goes to sign-in. ``open_credit`` is what the contact's open credit notes still have to apply or refund,
    shown under Outstanding: the aging report nets it, the awaiting-payment list does not."""
    date_from, date_to = _resolve_preset("this_fy", company)
    scope = {"doc_type": "invoice", "contact_id": contact_id}
    try:
        ytd, open_, credit = await _asyncio.gather(
            api.get_doc_summary(token, scope | date_params(date_from, date_to)),
            api.get_doc_summary(token, scope),
            api.get_doc_summary(token, scope | {"doc_type": "credit_note"}),
        )
    except APIError as e:
        if e.status == 401:
            raise
        return {"invoiced": None, "paid": None, "outstanding": None, "open_credit": None}
    return {"invoiced": ytd.get("all_issued_total"), "paid": ytd.get("ar_paid"),
            "outstanding": open_.get("awaiting_payment_total"), "open_credit": credit.get("open_credit_total")}


def _financial_summary(docs: list[dict], contact_id: str = "", invoice_totals: dict | None = None,
                       consigned_total: float | None = None, on_memo_total: float | None = None) -> FT:
    """Render the financial summary cards for a contact.

    invoice_totals holds the Total invoiced, Total paid and Outstanding figures
    (``_invoice_totals``); a missing figure shows as EMPTY, never as 0.00.
    consigned_total / on_memo_total are the live value of goods currently held on
    consignment from this supplier (at cost) and currently out on memo to this customer
    (at the price they were quoted). Both come from the contact-scoped holdings filter,
    so each card's number is the value of the very list it links to. None means the
    figure was unavailable (e.g. the caller could not reach the API, or costs are
    hidden from this role), and the card falls back to the document-derived total.
    """
    totals = invoice_totals or {}

    def _money(key: str) -> str:
        value = totals.get(key)
        return fmt_money(value, None) if value is not None else EMPTY

    invoices = [d for d in docs if d.get("doc_type") == "invoice"]

    # Avg days to pay (all-time, not just YTD): from issue to the last active payment of each
    # paid invoice.
    days = []
    for d in invoices:
        paid_on, issued_on = settled_on(d), doc_value(d, "issue_date")
        if d.get("status") == "paid" and paid_on and issued_on:
            try:
                days.append((date.fromisoformat(paid_on) - date.fromisoformat(str(issued_on)[:10])).days)
            except (ValueError, TypeError):
                pass
    avg_dtp = f"{sum(days) // len(days)}d" if days else EMPTY

    # Consignment: value of goods still held from this supplier. Prefer the live holdings
    # figure (the value of the items the card links to); fall back to the document totals
    # when it is unavailable, which reads as the original consigned value.
    if consigned_total is None:
        consignment_docs = [d for d in docs if d.get("doc_type") == "consignment_in"]
        total_consigned = money_total(
            d.get("total") for d in consignment_docs if d.get("status") not in ("void", "converted"))
    else:
        total_consigned = consigned_total

    def _card(label: str, value: str, sub_label: str = "", href: str = "") -> FT:
        label_el = Div(
            Span(label),
            Span(sub_label, cls="financial-card-sublabel") if sub_label else "",
            cls="financial-card-label",
        )
        content = [label_el, Div(value, cls="financial-card-value")]
        if href:
            return A(*content, href=safe_url(href), cls="financial-card financial-card--link")
        return Div(*content, cls="financial-card")

    ytd_filter = "&preset=this_fy"
    contact_filter = f"&contact_id={contact_id}" if contact_id else ""

    return Div(
        _card(t("contacts.total_invoiced"), _money("invoiced"), sub_label=t("contacts.year_to_date"),
              href=f"/docs?type=invoice{contact_filter}{ytd_filter}" if contact_id else ""),
        _card(t("contacts.total_paid"), _money("paid"), sub_label=t("contacts.paid_year_to_date"),
              href=f"/docs?type=invoice&all_issued=1{contact_filter}{ytd_filter}" if contact_id else ""),
        _card(t("th.outstanding"), _money("outstanding"),
              sub_label=t("contacts.open_credit", amount=_money("open_credit")) if to_decimal(totals.get("open_credit")) else "",
              href=(f"/docs?type=invoice&awaiting_only=1{contact_filter}&preset=all"
                    if contact_id else "")),
        _card(t("contacts.avg_days_to_pay"), avg_dtp),
        # An unavailable figure shows as EMPTY rather than 0.00, which would wrongly read
        # as "this customer is holding nothing of ours".
        _card(t("inventory.status_on_memo"), fmt_money(on_memo_total, None) if on_memo_total is not None else EMPTY,
              sub_label=t("contacts.out_to_customer"),
              href=f"/inventory?on_memo_to={contact_id}" if (contact_id and on_memo_total is not None) else ""),
        _card(t("contacts.consignment"), fmt_money(total_consigned, None),
              sub_label=t("contacts.held_from_supplier") if consigned_total is not None else "",
              href=(f"/inventory?consigned_from={contact_id}" if (contact_id and consigned_total is not None)
                    else (f"/docs?type=consignment_in{contact_filter}" if contact_id else ""))),
        cls="financial-cards",
    )


def _address_card(cid: str, addr: dict, names: dict[str, str], *, read_only: bool = False) -> FT:
    """Render a single address card with edit/delete/make-primary actions; ``names`` are the
    subdivision names by code."""
    addr_id = addr.get("address_id", "")
    _dom = f"addr-{addr_id.replace(':', '-')}"  # address ids contain ':' which is invalid in a CSS id selector
    addr_type = addr.get("address_type", "billing")
    is_default = bool(addr.get("is_default"))
    lines = [P(addr.get("line1", ""))] if addr.get("line1") else []
    if addr.get("line2"):
        lines.append(P(addr["line2"]))
    city_parts = [addr.get("city", ""), addr.get("state", ""), addr.get("postal_code", "")]
    city_line = ", ".join(p for p in city_parts if p)
    if city_line:
        lines.append(P(city_line))
    if addr.get("country"):
        lines.append(P(addr["country"]))
    if code := addr.get("subdivision"):
        lines.append(P(subdivision_label(code, names)))
    if addr.get("attn"):
        lines.append(P(t("contacts.attn_line", value=addr['attn']), cls="addr-attn"))
    if not lines:
        lines = [P(EMPTY)]
    primary_btn = (
        Span(icon("star"), " ", t("label._primary"), cls="badge badge--primary", title=t("contacts.primary_addr_title"))
        if is_default else
        Button(icon("star"), " ", t("btn._make_primary"),
               hx_post=f"/contacts/{cid}/addresses/{addr_id}/make-primary",
               hx_target="#addresses-section",
               hx_swap="outerHTML",
               cls="btn btn--xs btn--ghost",
               title=t("contacts.set_primary_title"))
    )
    return Div(
        *lines,
        (Div(
            primary_btn,
            Button(icon("pencil"), hx_get=f"/contacts/{cid}/addresses/{addr_id}/edit", hx_target=f"#{_dom}", hx_swap="outerHTML", cls="btn btn--xs btn--secondary", title=t("btn.edit")),
            # The primary address can't be deleted - it keeps the contact (incl. the company) with a
            # billing address at all times; make another address primary first to remove this one.
            (Button("×", hx_delete=f"/contacts/{cid}/addresses/{addr_id}", hx_target="#addresses-section", hx_swap="outerHTML", hx_confirm=t("contacts.confirm_remove_address"), cls="btn btn--xs btn--danger", title=t("btn.remove"))
             if not is_default else None),
            cls="addr-actions",
        ) if not read_only else (Div(primary_btn, cls="addr-actions") if is_default else "")),
        cls="address-card", id=_dom,
    )


def _subdivision_group(addr: dict, settings: dict) -> FT:
    """The address form's region picker: the subdivisions the company's country pack lists."""
    names = subdivision_names(settings)
    return Div(Label(t("label.subdivision"), cls="form-label"),
               searchable_select("subdivision", [("", EMPTY)] + [(c, subdivision_label(c, names)) for c in names],
                                 value=addr.get("subdivision") or "", aria_label=t("label.subdivision")),
               cls="form-group")


def _addresses_section(contact: dict, settings: dict, *, read_only: bool = False) -> FT:
    """Render addresses in two columns: Billing | Shipping, each with Make Primary."""
    cid = contact.get("entity_id") or contact.get("id") or ""
    names = subdivision_names(settings)
    addresses = list(contact.get("addresses") or [])
    billing = [a for a in addresses if a.get("address_type") == "billing"]
    shipping = [a for a in addresses if a.get("address_type") == "shipping"]

    billing_col = Div(
        Div(H4(t("page.billing_addresses"), cls="addr-col-title"),
            (Button(t("btn._add_billing"), hx_get=f"/contacts/{cid}/addresses/new?type=billing", hx_target=f"#addr-new-billing", hx_swap="innerHTML", cls="btn btn--xs btn--secondary") if not read_only else ""),
            cls="addr-col-header"),
        *[_address_card(cid, a, names, read_only=read_only) for a in billing] if billing else [P(t("label.none_yet"), cls="empty-state-msg")],
        Div(id="addr-new-billing"),
        cls="addr-col",
    )
    shipping_col = Div(
        Div(H4(t("page.shipping_addresses"), cls="addr-col-title"),
            (Button(t("btn._add_shipping"), hx_get=f"/contacts/{cid}/addresses/new?type=shipping", hx_target=f"#addr-new-shipping", hx_swap="innerHTML", cls="btn btn--xs btn--secondary") if not read_only else ""),
            cls="addr-col-header"),
        *[_address_card(cid, a, names, read_only=read_only) for a in shipping] if shipping else [P(t("label.none_yet"), cls="empty-state-msg")],
        Div(id="addr-new-shipping"),
        cls="addr-col",
    )
    return Div(
        H3(t("page.addresses"), cls="section-title"),
        Div(billing_col, shipping_col, cls="addr-cols"),
        cls="section-card", id="addresses-section",
    )


def _people_section(contact: dict, *, read_only: bool = False) -> FT:
    """Render contact people list with add button."""
    cid = contact.get("entity_id") or contact.get("id") or ""
    people = list(contact.get("people") or [])
    cards = []
    for i, person in enumerate(people):
        pid = person.get("id", str(i))
        name_parts = [Span(person.get("name", ""), cls="person-name")]
        if person.get("role"):
            name_parts.append(Span(f" ({person['role']})", cls="person-role"))
        if person.get("is_primary"):
            name_parts.append(Span(icon("star"), cls="person-primary", title=t("label._primary")))
        extras = []
        if person.get("email"):
            extras.append(Div(person["email"], cls="person-email"))
        if person.get("phone"):
            extras.append(Div(person["phone"], cls="person-phone"))
        cards.append(Div(
            Div(*name_parts),
            *extras,
            (Div(
                Button(icon("pencil"), hx_get=f"/contacts/{cid}/people/{pid}/edit", hx_target=f"#person-{pid}", hx_swap="outerHTML", cls="btn btn--xs btn--secondary", title=t("btn.edit")),
                Button("×", hx_delete=f"/contacts/{cid}/people/{pid}", hx_target="#people-section", hx_swap="outerHTML", hx_confirm=t("contacts.confirm_remove_person"), cls="btn btn--xs btn--danger", title=t("btn.remove")),
                cls="person-actions",
            ) if not read_only else ""),
            cls="person-card", id=f"person-{pid}",
        ))
    if not cards:
        cards = [P(t("label.no_contact_people_yet"), cls="empty-state-msg")]
    return Div(
        H3(t("page.contact_people"), cls="section-title"),
        *cards,
        (Button(t("btn._add_person"), hx_get=f"/contacts/{cid}/people/new", hx_target="#person-new-form", hx_swap="innerHTML", cls="btn btn--secondary btn--sm") if not read_only else ""),
        Div(id="person-new-form"),
        cls="section-card", id="people-section",
    )


def _tab_bar(cid: str, active: str = "documents", lead_tabs: list | None = None, reload_documents: bool = False,
             documents: bool = True) -> FT:
    """HTMX-driven tab bar for Documents / Notes / Activity. lead_tabs prepends extra (key, label, href)
    tabs (e.g. the company's Files tab, which loads a different route than /contacts/{cid}/tab/{key}).
    reload_documents turns the Documents tab into a plain link to the contact page: after a failed
    documents read only a full page load restores the cards, files and documents together.
    documents=False leaves the Documents tab out, for a company that cannot open Documents."""
    tabs = [*(lead_tabs or []), *([("documents", t("page.documents"), None)] if documents else []),
            ("notes", t("label.notes"), None), ("activity", t("contacts.tab_activity"), None)]
    return Div(
        *[A(label, href=f"/contacts/{cid}", cls="tab active", id=f"tab-{key}")
          if reload_documents and key == "documents" else A(
            label,
            hx_get=(href or f"/contacts/{cid}/tab/{key}"),
            hx_target="#tab-content",
            hx_swap="innerHTML",
            cls="tab active" if key == active else "tab",
            id=f"tab-{key}",
            # JS: set active class on click
            onclick="document.querySelectorAll('.tab-bar .tab').forEach(t=>t.classList.remove('active'));this.classList.add('active');",
        ) for key, label, href in tabs],
        cls="tab-bar",
    )


def _documents_tab(docs: list[dict], contact: dict | None = None, contact_id: str = "", show_files: bool = True) -> FT:
    """Documents tab content: table of related docs (+ the file upload zone unless show_files=False).
    The Company Details page passes show_files=False because company files have their own page."""
    # Related documents table
    if not docs:
        docs_section = P(
            t("contacts.docs_empty"),
            cls="empty-state-msg",
        )
    else:
        sorted_docs = sorted(docs, key=lambda d: d.get("issue_date") or d.get("created_at") or "", reverse=True)
        rows = []
        for d in sorted_docs:
            doc_id = d.get("entity_id") or d.get("id", "")
            rows.append(Tr(
                Td(A(format_value(doc_ref_label(d)), href=f"/docs/{doc_id}", cls="table-link")),
                Td(format_value(d.get("doc_type"), "badge", domain="doc_type")),
                Td(format_value(str(d.get("issue_date") or "")[:10] or None)),
                Td(format_value(d.get("total"), "money", d.get("currency")), cls="cell--number"),
                Td(doc_status_badge(d.get("doc_type"), d.get("status"))),
                cls="data-row",
            ))
        docs_section = Table(
            Thead(Tr(Th(t("th.doc")), Th(t("th.doc_type")), Th(t("th.date")), Th(t("th.total"), cls="cell--number"), Th(t("th.status")))),
            Tbody(*rows),
            cls="data-table sticky-head",
        )

    # Files / upload section (suppressed on the Company Details page - files live on Company Files)
    if show_files and contact is not None and contact_id:
        files_content = _files_section(contact, contact_id, docs)
    else:
        files_content = ""

    return Div(docs_section, files_content)


async def _company_timezone(token: str) -> str:
    """Return the company's configured timezone string, defaulting to UTC."""
    try:
        company = await api.get_company(token)
        return company.get("timezone") or "UTC"
    except Exception:
        return "UTC"


def _notes_tab(contact_id: str, notes: list[dict], tz: str = "UTC", *, read_only: bool = False) -> FT:
    """Notes tab content: add form + timeline. Delegates to shared notes_tab component."""
    return _shared_notes_tab(
        entity_id=contact_id,
        notes=notes,
        add_url=f"/contacts/{contact_id}/notes",
        edit_url=f"/contacts/{contact_id}/notes/{{note_id}}/edit",
        delete_url=f"/contacts/{contact_id}/notes/{{note_id}}",
        refresh_target="#tab-content",
        note_field="note",
        author_field="author_name",
        tz=tz,
        read_only=read_only,
    )


def _contact_ledger_table(ledger: list[dict], docs_on: bool) -> FT:
    """Activity history section for contact detail page."""
    from ui.components.activity import history_table
    return history_table(ledger, max_display=10, docs_on=docs_on, section_cls="section",
                         empty_msg=t("activity.empty"))


def _contacts_bulk_toolbar() -> FT:
    """Sticky bulk action toolbar for the contacts list. Hidden until rows are selected."""
    return Div(
        Span(t("doc.0_selected"), id="contact-bulk-count", cls="bulk-count"),
        Button(t("btn.clear"), id="contact-bulk-clear-btn", cls="btn btn--ghost btn--sm",
               style="display:none", data_zero=t("doc.0_selected"),
               onclick=(
                   "CelerpSelection.clear();CelerpSelection.syncCheckboxes();"
                   "document.getElementById('contact-bulk-count').textContent=this.dataset.zero;"
                   "document.getElementById('contact-bulk-toolbar').classList.remove('is-active');"
                   "this.style.display='none';"
                   "_resetBulkActions();"
               )),
        Select(
            Option(t("inv.action"), value="", disabled=True, selected=True),
            Option(t("btn.export_csv") + t("contacts.selected_suffix"), value="contact-export"),
            Option(t("inv.merge"), value="contact-merge"),
            Option(t("btn.delete"), value="delete"),
            id="contact-bulk-select", cls="form-input form-input--sm",
            onchange="contactBulkChanged(this.value)",
        ),
        Div(id="contact-bulk-context"),
        Div(id="bulk-action-result"),
        _contact_bulk_templates(),
        id="contact-bulk-toolbar",
        cls="bulk-toolbar",
    )


def _contact_bulk_templates() -> FT:
    """Hidden <template> elements for contact bulk action context UI."""
    from fasthtml.common import Template as _Tpl
    merge_tpl = _Tpl(
        Div(
            P(t("contacts.merge_prompt"),
              cls="meta-value", style="margin-bottom:0.5rem;font-size:0.85rem;"),
            Div(id="contact-merge-radio-list",
                data_merge_failed=t("contacts.merge_failed")),
            Button(t("btn.confirm_merge"), type="button", id="contact-merge-confirm-btn",
                   cls="btn btn--primary btn--sm", style="margin-top:0.75rem;",
                   disabled=True,
                   onclick="contactMergeSubmit()"),
            Script("""
(function(){
  var list = document.getElementById('contact-merge-radio-list');
  if (!list) return;
  var all = CelerpSelection.all();
  Object.keys(all).forEach(function(id) {
    var meta = all[id];
    var label = document.createElement('label');
    label.style.cssText = 'display:flex;align-items:center;gap:0.5rem;margin:0.25rem 0;font-size:0.85rem;cursor:pointer;';
    var radio = document.createElement('input');
    radio.type = 'radio'; radio.name = 'contact-merge-winner'; radio.value = id;
    radio.addEventListener('change', function() {
      document.getElementById('contact-merge-confirm-btn').disabled = false;
    });
    label.appendChild(radio);
    label.appendChild(document.createTextNode(meta.name || id));
    list.appendChild(label);
  });
  window.contactMergeSubmit = function() {
    var winner = document.querySelector('input[name="contact-merge-winner"]:checked');
    if (!winner) return;
    var sources = CelerpSelection.ids().filter(function(id) { return id !== winner.value; });
    fetch('/crm/contacts/merge', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({target_contact_id: winner.value, source_contact_ids: sources})
    }).then(function(r) { return r.json(); }).then(function(d) {
      if (d.merged_into) {
        celerpGo('/contacts/' + encodeURIComponent(d.merged_into));
      } else {
        var res = document.getElementById('bulk-action-result');
        if (res) res.replaceChildren(celerpNode('p', {'class': 'flash flash--error'}, [d.detail || list.dataset.mergeFailed]));
      }
    }).catch(function(err) {
      var res = document.getElementById('bulk-action-result');
      if (res) res.replaceChildren(celerpNode('p', {'class': 'flash flash--error'}, [list.dataset.mergeFailed]));
    });
  };
  if (window.htmx) htmx.process(list.parentElement);
})();
"""),
            cls="bulk-context",
        ),
        id="tpl-contact-merge",
    )
    return merge_tpl


def _contacts_content(
    contact_type: str,
    contacts: list[dict],
    q: str,
    page: int,
    total: int,
    per_page: int,
    sort: str,
    sort_dir: str,
    currency: str | None = None,
    layout: dict | None = None,
) -> FT:
    """Inner content fragment for contacts list - used by full page and HTMX partial. ``layout``
    is the signed-in user's saved column setup for this list."""
    schema = _contact_schema(contact_type)
    # All columns are rendered in the DOM so the column manager can toggle them.
    # show_in_table controls only the visible set until the user saves their own.
    base_url = f"/contacts/{contact_type}s"
    create_url = f"/contacts/create?type={contact_type}"
    extra_params = {"type": contact_type, "q": q, "dir": sort_dir} if q else {"type": contact_type, "dir": sort_dir}
    link_fn = {"name": "/contacts/{id}", "company_name": "/contacts/{id}"}

    if not contacts:
        label = display_enum(contact_type, "contact_type")
        table_content = Div(
            empty_state_cta(
                t("contacts.empty_none", type=label),
                t("contacts.add_type", type=label),
                create_url,
                hx_post=True,
            ),
        )
    else:
        table_content = data_table(
            schema,
            [{**c, "_row_read_only": True} if c.get("is_self") else c for c in contacts],
            entity_type=f"{contact_type}s",
            layout=layout,
            sort_key=sort,
            sort_dir=sort_dir,
            sort_url="/contacts/content",
            extra_params=extra_params,
            currency=currency,
            sort_target="#contacts-content",
            show_row_menu=False,
            show_checkboxes=True,
            selection_key="celerp_contact_selection",
            link_fn=link_fn,
            auto_hide_empty=False,
            edit_url_tpl="/contacts/{id}/field/{field}/edit",
        )

    own = next((c for c in contacts if c.get("is_self")), None)
    own_note = P(t("contacts.own_record_note", name=own.get("name") or EMPTY), " ",
                 A(t("settings.company_details"), href=f"/contacts/{own.get('id') or own.get('entity_id')}"), ".",
                 cls="form-hint") if own else ""
    # The list fills a tall window and only its rows scroll (celerp-page.js, GEN-069); its footer's
    # first row counts every match, or says "N selected" while rows are ticked, and the second
    # holds the rows per page, the range and the pager.
    return Div(
        own_note,
        table_content,
        list_footer(Span(t("label.list_count", label=t("nav.customers" if contact_type == "customer" else "nav.vendors"), count=total),
                         cls="doc-summary-item"),
                    pagination(page, total, per_page, base_url,
                               f"type={contact_type}&q={_quote_plus(q)}&sort={sort}&dir={sort_dir}".strip("&"))),
        id="contacts-content", data_list_fill="1", **selection_view(type=contact_type, q=q),
    )


async def _contact_cards(token: str, contact_type: str, label: str, total: int, q: str, currency: str | None,
                         can_view_documents: bool) -> FT:
    """The cards above Customers and Vendors: how many there are, and what they owe (customers) or
    are owed (vendors). Each card counts what it opens, so a search does not change them, and the
    document cards show only to a role that may open those documents."""
    doc_type = "invoice" if contact_type == "customer" else "bill"
    try:
        if q:
            total = (await api.list_contacts(token, {"limit": 1, "contact_type": contact_type})).get("total", 0)
        sm = await api.get_doc_summary(token, {"doc_type": doc_type}) if can_view_documents else None
    except APIError as e:
        if e.status == 401:
            raise
        sm = None
    cards = [{"label": label, "count": total, "status": "", "color": "blue"}]
    if sm:
        def card(key: str, flag: str, name: str, color: str) -> dict:
            # The summary values receivables only: a bill card shows its count.
            return {"label": t(f"contacts.card_{name}_{doc_type}s"), "count": sm.get(f"{key}_count", 0), "color": color,
                    "total": sm.get(f"{key}_total", 0) if doc_type == "invoice" else None, "_active_key": name,
                    "_url": f"/docs?type={doc_type}&{flag}=1&preset=all"}
        cards += [card("awaiting_payment", "awaiting_only", "unpaid", "yellow"),
                  card("overdue", "overdue_only", "overdue", "red")]
    shown = status_cards(cards, f"/contacts/{contact_type}s", "", currency=currency, show_all_card=False)
    unvalued = (sm or {}).get("awaiting_unvalued_count") if doc_type == "invoice" else 0
    return Div(shown, P(t("chip.not_in_totals", n=unvalued), cls="doc-summary-item doc-summary-alert")) if unvalued else shown


async def _contacts_page_shell(contact_type: str, contacts: list[dict], request: Request, q: str, page: int, total: int, per_page: int, sort: str, sort_dir: str, currency: str | None = None, settings: dict | None = None) -> FT:
    """Renders the full contact list page for customers or vendors."""
    nav_key = "customers" if contact_type == "customer" else "vendors"
    label = t(f"nav.{nav_key}")
    base_url = f"/contacts/{contact_type}s"
    create_url = f"/contacts/create?type={contact_type}"
    search_url = f"/contacts/content?type={contact_type}"
    schema = _contact_schema(contact_type)
    et = f"{contact_type}s"
    layout = (await api.column_layouts(_token(request))).get(et)

    _settings = settings or {}
    _role = _get_role(request)
    _can_edit = role_has_permission(_settings, _role, "edit_contacts")
    _can_import_export = role_has_permission(_settings, _role, "import_export_data")
    _bulk_cfg = {
        "selectedTpl": t("label.n_selected"),
        "confirmDelete": t("contacts.confirm_bulk_delete"),
        "deletedTpl": t("contacts.deleted_count"),
        "deleteFailed": t("contacts.delete_failed"),
    }
    search = search_bar(placeholder=t(f"contacts.search_{nav_key}_placeholder"), target="#contacts-content",
                        url=search_url, value=q)
    return await base_shell(
        Div(
            list_page_header(
                label,
                Button(t(f"contacts.new_{contact_type}"), hx_post=create_url, hx_swap="none", cls="btn btn--primary") if _can_edit else "",
                A(t("btn.export_csv"), href=f"{base_url}/export/csv", cls="btn btn--secondary") if _can_import_export else "",
                A(import_icon(), t("btn.import"), href="/crm/import/contacts", cls="btn btn--secondary", data_import_hint=True) if _can_import_export else "",
            ),
            await _contact_cards(_token(request), contact_type, label, total, q, currency,
                                 role_has_permission(_settings, _role, "view_documents")),
            list_toolbar(
                filter_panel(base_url, filter_field(t(f"contacts.search_{nav_key}"), search, field_id="search-input", wide=True),
                             reset_href=base_url, panel_id="contact-filters"),
                column_manager(schema, et, layout=layout)),
            _contacts_bulk_toolbar(),
            _contacts_content(contact_type, contacts, q, page, total, per_page, sort, sort_dir, currency, layout),
            Script("""
(function(){
  var PAGE = JSON.parse(document.currentScript.dataset.cfg);
  var CFG = PAGE.bulk;
  var CONTACT_TYPE = PAGE.contactType;
  function updateContactBulkToolbar(){
    var n = typeof CelerpSelection !== 'undefined' ? CelerpSelection.count() : 0;
    var toolbar = document.getElementById('contact-bulk-toolbar');
    var countEl = document.getElementById('contact-bulk-count');
    var clearBtn = document.getElementById('contact-bulk-clear-btn');
    if (countEl) countEl.textContent = CFG.selectedTpl.replace('{n}', n);
    if (toolbar) toolbar.classList.toggle('is-active', n > 0);
    if (clearBtn) clearBtn.style.display = n > 0 ? '' : 'none';
  }
  window.contactBulkChanged = function(action){
    var ctx = document.getElementById('contact-bulk-context');
    if (ctx) ctx.replaceChildren();
    document.getElementById('bulk-action-result').replaceChildren();
    if (action === 'contact-export'){
      var ids = typeof CelerpSelection !== 'undefined' ? CelerpSelection.ids() : [];
      if (!ids.length) return;
      var qs = ids.map(function(id){return 'selected=' + encodeURIComponent(id);}).join('&');
      celerpGo('/contacts/' + CONTACT_TYPE + 's/export/csv?' + qs);
      return;
    }
    if (action === 'delete'){
      celerpConfirm(CFG.confirmDelete).then(function(yes){ if (!yes) return;
      var ids = typeof CelerpSelection !== 'undefined' ? CelerpSelection.ids() : [];
      fetch('/crm/contacts/bulk/delete', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({contact_ids: ids})
      }).then(function(r){ return r.json(); }).then(function(d){
        var res = document.getElementById('bulk-action-result');
        if (d.deleted !== undefined){
          res.replaceChildren(celerpNode('p', {'class': 'flash flash--success'}, [CFG.deletedTpl.replace('{n}', d.deleted)]));
          setTimeout(function(){ sessionStorage.removeItem('celerp_contact_selection'); window.location.reload(); }, 800);
        } else {
          res.replaceChildren(celerpNode('p', {'class': 'flash flash--error'}, [d.detail || CFG.deleteFailed]));
        }
      }).catch(function(err){
        document.getElementById('bulk-action-result').replaceChildren(celerpNode('p', {'class': 'flash flash--error'}, [CFG.deleteFailed]));
      });
      });
      return;
    }
    if (action === 'contact-merge'){
      var tpl = document.getElementById('tpl-contact-merge');
      if (!tpl || !ctx) return;
      var clone = tpl.content.cloneNode(true);
      ctx.appendChild(clone);
      if (window.htmx) htmx.process(ctx);
      return;
    }
  };
  // Hook into CelerpSelection updates: after the settle, when the table's own script has kept
  // the selection to the view now shown (INV-038).
  document.body.addEventListener('htmx:afterSettle', function(e){
    if (e.detail && e.detail.target && e.detail.target.id === 'contacts-content'){
      if (typeof CelerpSelection !== 'undefined') CelerpSelection.syncCheckboxes();
      updateContactBulkToolbar();
    }
  });
  document.addEventListener('change', function(e){
    if (e.target && e.target.classList.contains('row-select')) updateContactBulkToolbar();
  });
  document.body.addEventListener('celerpSelectionClear', updateContactBulkToolbar);
  updateContactBulkToolbar();
})();
""", data_cfg=js_value({'bulk': _bulk_cfg, 'contactType': contact_type})),
            cls="list-page",
        ),
        title=page_title(f"nav.{nav_key}"),
        nav_active=nav_key,
        request=request,
    )



def _clean_external_ref(ref: str | None) -> str | None:
    if not ref:
        return None
    import re
    m = re.match(r"gc:(customer|supplier|contact):(\d+)", ref)
    if m:
        return f"{m.group(1).title()} #{m.group(2)}"
    return ref


async def build_contact_detail(contact: dict, docs: list, vocab: list, company: dict, request: Request, *,
                         contact_id: str = "", show_financials: bool = True, show_delete: bool = True,
                         show_contact_addresses: bool = True, extra_sections: list | None = None,
                         back: tuple | None = None, nav_active: str | None = None,
                         title: str | None = None,
                         consigned_total: float | None = None,
                         on_memo_total: float | None = None,
                         invoice_totals: dict | None = None,
                         docs_error: FT | None = None, read_only: bool = False) -> FT:
    """Shared assembly for the contact detail page. The Company Details page reuses this verbatim with
    show_financials=False / show_delete=False / show_contact_addresses=False (the company is its own
    customer+vendor self-contact, and it has no financial-summary-against-itself) - one page layout, no
    fork. The only differences are the conditional sections gated by the flags. ``docs_error`` is the
    notice for a failed documents read: it replaces the Documents tab and the document-derived
    financial cards, which would otherwise show figures computed from an empty list. While the
    company cannot open Documents there is no Documents tab and no financial cards; the contact's
    files get their own tab, open by default."""
    contact_name = contact.get("name", t("contacts.contact_name_fallback"))
    contact_type = contact.get("contact_type", "")
    if back is not None:
        back_label, back_href = back
        nav_active_key = nav_active or back_label.lower()
    elif contact_type == "vendor":
        back_label, back_href, nav_active_key = t("nav.vendors"), "/contacts/vendors", "vendors"
    else:
        back_label, back_href, nav_active_key = t("nav.customers"), "/contacts/customers", "customers"
    if nav_active:
        nav_active_key = nav_active
    cid = contact.get("entity_id") or contact.get("id") or contact_id
    is_deleted = bool(contact.get("deleted"))
    page_title = title or contact_name
    docs_on = can_open(company, "celerp-docs")

    autofocus_script = (
        Script("document.querySelector('.cell--clickable')?.click();")
        if contact_name in {_placeholder_name(kind) for kind in _PLACEHOLDER_KEYS} else ""
    )

    delete_btn = "" if (is_deleted or not show_delete) else Script("""
(function(){
  var CFG = JSON.parse(document.currentScript.dataset.cfg);
  var FAILED = CFG.failed;
  var btn = document.getElementById('contact-delete-btn');
  if (!btn) return;
  btn.addEventListener('click', function(){
    celerpConfirm(CFG.confirm).then(function(yes){ if (!yes) return;
    fetch('/crm/contacts/bulk/delete', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({contact_ids: [CFG.cid]})
    }).then(function(r){ return r.json(); }).then(function(d){
      if (d.deleted !== undefined) {
        sessionStorage.removeItem('celerp_contact_selection');
        celerpGo(CFG.backHref);
      } else {
        celerpToast(d.detail || FAILED, 'error');
      }
    }).catch(function(err){ celerpToast(FAILED, 'error'); });
    });
  });
})();
""", data_cfg=js_value({'confirm': t('contacts.confirm_delete_contact'), 'cid': cid, 'backHref': back_href, 'failed': t('contacts.delete_failed')}))

    # The header holds the page's action (GEN-026): Delete, or the Deleted mark of a deleted contact.
    header_action = (Button(t("btn.delete_contact"), id="contact-delete-btn", cls="btn btn--danger", type="button")
                     if (show_delete and not is_deleted) else
                     (Span(t("label.deleted"), cls="status-badge status-badge--void") if is_deleted else ""))

    return await base_shell(
        breadcrumbs([(t("nav.dashboard"), "/dashboard"), (back_label, back_href),
                     (Span(page_title, id="contact-name-crumb"), None)]),
        page_header(Span(page_title, id="contact-name-title"), header_action),
        autofocus_script,
        delete_btn,
        *([_financial_summary(docs, contact_id=cid, invoice_totals=invoice_totals,
                              consigned_total=consigned_total, on_memo_total=on_memo_total)]
          if show_financials and docs_on and docs_error is None else []),
        Div(
            Div(
                _contact_info_card(contact, read_only=read_only),
                _people_section(contact, read_only=read_only),
                cls="detail-col-left",
            ),
            Div(
                _settings_card(contact, read_only=read_only),
                _contact_tags_section(contact, vocab, read_only=read_only),
                cls="detail-col-right",
            ),
            # One column within the detail width, as every record page (GEN-026).
            cls="detail-layout detail-layout--single detail-page",
        ),
        *([_addresses_section(contact, company.get("settings") or {}, read_only=read_only)] if show_contact_addresses else []),
        _tax_ids_section(contact, company.get("settings") or {}, read_only=read_only),
        pack_fields_card(f"/contacts/{cid}", "contact", company.get("settings") or {}, contact.get("attributes"),
                         contact.get("field_messages"), read_only=read_only),
        *(extra_sections or []),
        _tab_bar(cid, reload_documents=docs_error is not None) if docs_on else
        _tab_bar(cid, active="files", lead_tabs=[("files", t("label.files"), None)], documents=False),
        Div(
            (docs_error if docs_error is not None else _documents_tab(docs, contact, cid, show_files=not read_only)) if docs_on else
            _files_section(contact, cid, read_only=read_only),
            id="tab-content",
        ),
        title=f"{page_title} - Celerp",
        nav_active=nav_active_key,
        extra_head=_phone_head_items(),
        request=request,
    )


# The translated name of each contact import target.
_CONTACT_IMPORT_LABEL_KEYS = {
    "name": "field.label.name", "company_name": "label.company_name", "website": "import.field.website",
    "currency": "field.currency", "phone": "field.contact_phone", "email": "field.contact_email",
    "billing_address": "field.contact_billing_address", "tax_id": "field.contact_tax_id", "tax_ids": "field.contact_tax_ids",
    "credit_limit": "label.credit_limit", "contact_type": "label.contact_type", "payment_terms": "field.payment_terms",
}


async def _save_pack_fields(token: str, contact_id: str, edited_from: dict, attributes: dict) -> dict:
    return await api.patch_contact(token, contact_id, {"attributes": {
        "old": edited_from, "new": attributes, "old_fingerprint": list_fingerprint(edited_from)}})


def setup_routes(app):
    add_pack_field_routes(app, "/contacts/{entity_id}", "contact",
                          pack_fields_state(lambda token, entity_id: api.get_contact(token, entity_id), "edit_contacts", _get_role),
                          _save_pack_fields, _token)

    # ── /contacts/customers ───────────────────────────────────────────────

    @app.get("/contacts")
    async def contacts_landing(request: Request):
        return RedirectResponse("/contacts/customers", status_code=302)

    @app.get("/contacts/customers")
    async def customers_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        from ui.routes.settings import _check_permission
        denied = await _check_permission(request, "view_contacts", page_view=True)
        if denied:
            return denied
        q = request.query_params.get("q", "")
        page = int(request.query_params.get("page", 1))
        sort = request.query_params.get("sort", "created_at")
        sort_dir = request.query_params.get("dir", "desc")
        per_page = per_page_value(request.query_params.get("per_page"), _PER_PAGE)

        params = {"limit": per_page, "offset": (page - 1) * per_page, "contact_type": "customer"}
        if q:
            params["q"] = q
        try:
            resp = await api.list_contacts(token, params)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            resp = {"items": [], "total": 0}
        try:
            company = await api.get_company(token)
        except APIError:
            company = {}

        contacts = resp.get("items", [])
        total = resp.get("total", len(contacts))
        currency = company.get("currency")
        # Placeholder entries bubble to the top so users notice them
        _placeholder = _placeholder_name("customer")
        contacts = sorted(contacts, key=lambda c: (0 if (c.get("name") or "").strip() == _placeholder else 1))
        return await _contacts_page_shell("customer", contacts, request, q, page, total, per_page, sort, sort_dir, currency, settings=company.get("settings") or {})

    # ── /contacts/vendors ─────────────────────────────────────────────────

    @app.get("/contacts/vendors")
    async def vendors_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        from ui.routes.settings import _check_permission
        denied = await _check_permission(request, "view_contacts", page_view=True)
        if denied:
            return denied
        q = request.query_params.get("q", "")
        page = int(request.query_params.get("page", 1))
        sort = request.query_params.get("sort", "created_at")
        sort_dir = request.query_params.get("dir", "desc")
        per_page = per_page_value(request.query_params.get("per_page"), _PER_PAGE)

        params = {"limit": per_page, "offset": (page - 1) * per_page, "contact_type": "vendor"}
        if q:
            params["q"] = q
        try:
            resp = await api.list_contacts(token, params)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            resp = {"items": [], "total": 0}
        try:
            company = await api.get_company(token)
        except APIError:
            company = {}

        contacts = resp.get("items", [])
        total = resp.get("total", len(contacts))
        currency = company.get("currency")
        # Placeholder entries bubble to the top so users notice them
        _placeholder = _placeholder_name("vendor")
        contacts = sorted(contacts, key=lambda c: (0 if (c.get("name") or "").strip() == _placeholder else 1))
        return await _contacts_page_shell("vendor", contacts, request, q, page, total, per_page, sort, sort_dir, currency, settings=company.get("settings") or {})

    # ── /contacts/search-options ──────────────────────────────────────────

    @app.get("/contacts/search-options")
    async def contacts_search_options(request: Request):
        """HTMX: combobox option fragments for the contact picker server-side search.

        Used by documents.py and the journal entry form (search_url= param).
        Returns empty body when q is blank so JS can restore the static list.
        When q is set, searches all contacts (no 500-cap) and returns option HTML.

        Query params:
          q            - search string
          contact_type - 'customer', 'vendor', or 'all' (default: 'customer')
          field        - 'contact_company_name' or anything else (default: contact_id behaviour)
          add_new      - '0' drops the add-new option, for pickers with nowhere to
                         put a half-made contact. Anything else keeps it.
        """
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R(status_code=200, content="")
        q = request.query_params.get("q", "").strip()
        if not q:
            return _R(status_code=200, content="")
        contact_type = request.query_params.get("contact_type", "customer")
        if contact_type not in ("customer", "vendor", "all"):
            contact_type = "customer"
        field = request.query_params.get("field", "contact_id")
        add_new = request.query_params.get("add_new", "1") != "0"
        query = {"q": q}
        # "all" is a party search: a journal line can name either side of the
        # books, so it asks for the whole contact list rather than one type of it.
        if contact_type != "all":
            query["contact_type"] = contact_type
        try:
            resp = await api.list_contacts(token, query)
            contacts = resp.get("items", [])
        except APIError:
            contacts = []

        if field == "contact_company_name":
            opts = [
                (c.get("entity_id") or c.get("id") or "", c.get("company_name") or c.get("name") or "")
                for c in contacts if c.get("company_name")
            ]
        else:
            opts = [
                (c.get("entity_id") or c.get("id") or "", c.get("name") or c.get("entity_id") or c.get("id") or "")
                for c in contacts
            ]
            if add_new:
                opts.append(("__new__", "+ Add new contact"))

        opt_els = [
            Div(label, cls="combobox-option" + (" combobox-option--new" if val.startswith("__new__") else ""), data_value=val)
            for val, label in opts
        ]
        has_real_contacts = any(not val.startswith("__new__") for val, _ in opts)
        opt_els.append(Div(t("msg.no_results"), cls="combobox-option combobox-option--empty",
                           style="display:none" if has_real_contacts else ""))
        return html_response(tuple(opt_els))

    # ── /contacts/search ─────────────────────────────────────────────────

    @app.get("/contacts/search")
    async def contacts_search(request: Request):
        """Legacy search endpoint — delegates to /contacts/content."""
        return RedirectResponse(f"/contacts/content?{request.query_params}", status_code=302)

    # ── /contacts/content ────────────────────────────────────────────────

    @app.get("/contacts/content")
    async def contacts_content(request: Request):
        """HTMX partial: returns #contacts-content fragment for sort/search/filter."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        q = request.query_params.get("q", "")
        contact_type = request.query_params.get("type", "customer")
        if contact_type not in ("customer", "vendor"):
            contact_type = "customer"
        page = int(request.query_params.get("page", 1))
        sort = request.query_params.get("sort", "created_at")
        sort_dir = request.query_params.get("dir", "desc")
        per_page = per_page_value(request.query_params.get("per_page"), _PER_PAGE)

        params = {"limit": per_page, "offset": (page - 1) * per_page, "contact_type": contact_type}
        if q:
            params["q"] = q
        try:
            resp = await api.list_contacts(token, params)
        except APIError as e:
            if e.status == 401:
                raise
            resp = {"items": [], "total": 0}
        try:
            company = await api.get_company(token)
        except APIError:
            company = {}

        contacts = resp.get("items", [])
        total = resp.get("total", len(contacts))
        currency = company.get("currency")
        # Placeholder entries bubble to the top so users notice them
        _placeholder = f"New {contact_type.title()}"
        contacts = sorted(contacts, key=lambda c: (0 if (c.get("name") or "").strip() == _placeholder else 1))
        page_query = urlencode([(k, v) for k, v in request.query_params.multi_items() if k != "type"])
        return search_results(
            _contacts_content(contact_type, contacts, q, page, total, per_page, sort, sort_dir, currency,
                              (await api.column_layouts(token)).get(f"{contact_type}s")),
            f"/contacts/{contact_type}s?{page_query}",
        )

    # ── /contacts/create ─────────────────────────────────────────────────

    @app.post("/contacts/create")
    async def create_contact_route(request: Request):
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return _R("", status_code=401, headers={"HX-Redirect": "/login"})
        contact_type = request.query_params.get("type", "customer")
        if contact_type not in ("customer", "vendor", "both"):
            contact_type = "customer"
        default_name = _placeholder_name(contact_type)
        # Prevent duplicate placeholder entries
        try:
            existing_resp = await api.list_contacts(token, {"contact_type": contact_type, "limit": 500})
            existing = existing_resp.get("items", [])
            dup = next((c for c in existing if (c.get("name") or "").strip() == default_name), None)
            if dup:
                dup_id = dup.get("entity_id") or dup.get("id", "")
                return _R("", status_code=204, headers={"HX-Redirect": f"/contacts/{dup_id}"})
        except APIError as e:
            # A check that could not run creates nothing: it exists to stop a second placeholder.
            return api.refusal_response(e)
        try:
            result = await api.create_contact(token, {"name": default_name, "contact_type": contact_type})
            contact_id = result.get("entity_id") or result.get("id", "")
        except APIError as e:
            return api.refusal_response(e)
        return _R("", status_code=204, headers={"HX-Redirect": f"/contacts/{contact_id}"})

    # ── /contacts/sales (Sales Funnel page — registered before {contact_id} catch-all) ──
    # Route lives here to ensure correct ordering before {contact_id} catch-all.
    # Kanban builder is provided by celerp-sales-funnel if installed, otherwise a stub.

    @app.get("/contacts/sales")
    async def sales_funnel_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        show_closed = request.query_params.get("show_closed", "") == "1"
        try:
            from celerp_sales_funnel.ui_routes import _build_kanban
            kanban = await _build_kanban(token, show_closed)
            sfn_installed = True
        except ImportError:
            kanban = P(t("label.sales_funnel_module_not_installed"), cls="empty-state-msg")
            sfn_installed = False
        toggle = A(
            t("contacts.hide_closed") if show_closed else t("contacts.show_closed"),
            href=f"/contacts/sales{'?show_closed=1' if not show_closed else ''}",
            cls="btn btn--secondary btn--sm",
        ) if sfn_installed else ""
        return await base_shell(
            page_header(
                t("contacts.sales_funnel"),
                A(t("page.new_deal"), href="/crm/deals/new", cls="btn btn--primary") if sfn_installed else "", toggle,
            ),
            kanban,
            Span("", id="deal-error"),
            title=page_title("contacts.sales_funnel"),
            nav_active="sales-funnel",
            request=request,
        )

    # ── /contacts/{contact_id} ────────────────────────────────────────────

    @app.get("/contacts/{contact_id}")
    async def contact_detail(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            # A missing contact is final, so the API's own sentence stands alone; only a
            # temporary failure is worth Try again (the shell adds the button).
            body = ((str(e.detail), " ", A(t("contacts.back_to_list"), href="/contacts/customers")) if e.status == 404
                    else t("msg.contact_load_failed", detail=str(e.detail)))
            return await base_shell(
                breadcrumbs([(t("nav.dashboard"), "/dashboard"), (t("nav.customers"), "/contacts/customers")]),
                page_header(t("page.contact_detail")),
                files_error_block(body, e.status),
                title=page_title("nav.customers"), nav_active="customers", request=request,
            )
        company = await _get_company(token)
        own = bool(contact.get("is_self"))
        # The company's own contact is edited in Company Details, which only those who manage the
        # company's settings open; everyone else reads it here, and the API refuses their edits.
        if own and not _identity_read_only(contact, company):
            return RedirectResponse("/finance/company-details", status_code=302)
        docs_error = None
        try:
            docs = await _contact_docs(token, contact_id, company)
        except APIError as e:
            if e.status == 401:
                return RedirectResponse("/login", status_code=302)
            docs = []
            docs_error = files_error_block(
                t("msg.contact_documents_load_failed", detail=str(e.detail)), e.status)
        try:
            vocab = await api.get_contact_tags_vocabulary(token)
        except Exception:
            vocab = []

        # Live holdings behind the On Memo / Consignment cards. limit=1 because only the
        # scope-wide value_total is needed here; the full list is the click-through.
        # None (API unreachable, or costs hidden from this role) makes the card degrade
        # rather than assert a wrong figure.
        async def _holdings_total(param: str) -> float | None:
            try:
                resp = await api.list_items(token, {param: contact_id, "limit": 1})
            except Exception:
                return None
            return resp.get("value_total") if isinstance(resp, dict) else None

        # The money cards show only while the company can open Documents and its documents
        # loaded; otherwise nothing behind them is read.
        on_memo_total = consigned_total = invoice_totals = None
        if docs_error is None and can_open(company, "celerp-docs"):
            on_memo_total, consigned_total, invoice_totals = await _asyncio.gather(
                _holdings_total("on_memo_to"), _holdings_total("consigned_from"),
                _invoice_totals(token, contact_id, company),
            )

        return await build_contact_detail(contact, docs, vocab, company, request, contact_id=contact_id,
                                          on_memo_total=on_memo_total, consigned_total=consigned_total,
                                          invoice_totals=invoice_totals, docs_error=docs_error,
                                          show_financials=not own, show_delete=not own, read_only=own,
                                          extra_sections=[P(t("contacts.own_contact_read_only"),
                                                            cls="form-hint own-contact-note")] if own else None)

    # ── Company Details (Finance) ─────────────────────────────────────────
    # The company is its own customer+vendor self-contact, so this page is the same contact-detail
    # layout reused verbatim, minus the financial-summary cards (no financials against yourself) and
    # the delete affordance. Identity edits here flow to every customer/vendor context at once.

    async def _resolve_self_contact_id(token: str) -> str | None:
        """The company's own contact id: the cached settings value, else the contact flagged is_self.
        None means the company has none yet; a failed read raises APIError."""
        company = await api.get_company(token)
        sid = (company.get("settings") or {}).get("self_contact_id")
        if sid:
            return sid
        items = (await api.list_contacts(token, {"limit": 999})).get("items", [])
        for c in items:
            if c.get("is_self"):
                return c.get("id") or c.get("entity_id")
        return None

    @app.get("/finance/company-details")
    async def company_details(request: Request):
        from ui.routes.settings import _check_permission
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if (r := await _check_permission(request, "manage_company_settings")):
            return r
        try:
            sid = await _resolve_self_contact_id(token)
        except APIError as e:
            api.raise_if_signed_out(e)
            sid = None
        if not sid:
            return await base_shell(
                page_header(t("settings.company_details")),
                empty_state_cta(t("contacts.company_not_initialised")),
                title=page_title("settings.company_details"), nav_active="company-details", request=request,
            )
        try:
            contact = await api.get_contact(token, sid)
        except Exception:
            contact = {}
        try:
            company = await api.get_company(token)
        except Exception:
            company = {}
        # Organized like a customer/vendor page: Contact Info card (the company's identity - name, email,
        # phone) on the left, a Settings card (currency/timezone/fiscal, plus business
        # type for roles that may change it) on the right, then the dated tax numbers, then the
        # billing/shipping address book, then tabs. Files is the FIRST tab (the company's whole file
        # library, with a quick-upload dropzone); Documents/Notes/Activity follow. No tags / financial cards.
        from ui.routes.settings import _company_settings_card, company_logo_card
        from ui.i18n import get_lang
        try:
            files_html = await _company_files_section(token)
        except APIError as e:
            api.raise_if_signed_out(e)
            files_html = files_error_block(t("msg.files_load_failed", detail=str(e.detail)), e.status)
        return await base_shell(
            breadcrumbs([(t("nav.dashboard"), "/dashboard"), (t("settings.company_details"), None)]),
            page_header(t("settings.company_details")),
            P(t("contacts.identity_on_documents"), cls="form-hint"),
            Div(
                Div(_contact_info_card(
                    contact,
                    hide_fields=("currency", "billing_address", "shipping_address"),
                    company_name_help=t("contacts.company_name_help"),
                ), cls="detail-col-left"),
                Div(_company_settings_card(
                    company, get_lang(request),
                    can_change_business_type=role_has_permission(
                        company.get("settings") or {}, api.role_from_company(company),
                        "manage_company_lifecycle"),
                ), company_logo_card(company, get_lang(request)), cls="detail-col-right"),
                cls="detail-layout",
            ),
            _tax_ids_section(contact, company.get("settings") or {}),
            _addresses_section(contact, company.get("settings") or {}),
            _tab_bar(sid, active="company-files",
                     lead_tabs=[("company-files", t("label.files"), "/finance/company-files/_section")],
                     documents=can_open(company, "celerp-docs")),
            Div(files_html, id="tab-content"),
            title=page_title("settings.company_details"), nav_active="company-details",
            extra_head=_phone_head_items(), request=request,
        )

    @app.post("/finance/company-logo")
    async def company_logo_upload(request: Request):
        from ui.routes.settings import _check_permission
        if (r := await _check_permission(request, "manage_company_settings")):
            return r
        file = (await request.form()).get("file")
        if not hasattr(file, "read"):
            return await _company_logo_reply(request, t("msg.no_file_provided"))
        try:
            await api.set_company_logo(_token(request), await file.read(), file.filename or "logo",
                                       file.content_type or "application/octet-stream")
        except APIError as e:
            api.raise_if_signed_out(e)
            return await _company_logo_reply(request, api.error_message(e))
        return await _company_logo_reply(request)

    @app.delete("/finance/company-logo")
    async def company_logo_remove(request: Request):
        from ui.routes.settings import _check_permission
        if (r := await _check_permission(request, "manage_company_settings")):
            return r
        try:
            await api.remove_company_logo(_token(request))
        except APIError as e:
            api.raise_if_signed_out(e)
            return await _company_logo_reply(request, api.error_message(e))
        return await _company_logo_reply(request)

    async def _company_logo_reply(request: Request, error: str = "") -> tuple:
        """The logo card as it now stands, with the top of the side menu following it."""
        from ui.routes.settings import company_logo_card
        company = await api.get_company(_token(request))
        return (company_logo_card(company, get_lang(request), error, focus=True),
                sidebar_logos(company.get("settings"), company.get("name") or "", hx_swap_oob="true"))

    async def _company_files_section(token: str, **section_kwargs) -> FT:
        """Aggregate + render the read-only company-wide files section (company docs + item images +
        doc attachments). Shared by the page and its sort/pagination _section route. A failed read
        raises APIError: only a company that really has no self-contact, items or documents is empty.
        Item and document files are listed while the company can open Inventory and Documents."""
        company = await api.get_company(token)
        sid = await _resolve_self_contact_id(token)
        self_contact = (await api.get_contact(token, sid) or {}) if sid else {}
        items = ((await api.list_items(token, {"limit": 9999})).get("items", [])
                 if can_open(company, "celerp-inventory") else [])
        docs = ((await api.list_docs(token, {"limit": 9999})).get("items", [])
                if can_open(company, "celerp-docs") else [])
        files = _collect_company_files(self_contact, items, docs)
        # can_upload=True: the dropzone POSTs to base_url (/finance/company-files), which routes the file
        # onto the self-contact so it shows here AND in the company's customer/vendor entries. Item and
        # doc rows stay read-only via their per-row _no_delete override.
        return _shared_files_section(
            "company", "all", files, can_tag=False, can_describe=False, can_set_hero=False,
            can_upload=True, hide_product_images=True, show_linked=True, base_url="/finance/company-files",
            title=t("contacts.company_files_title"), **section_kwargs,
        )

    async def _company_files_reply(token: str, **section_kwargs):
        """The company files section, or the refusal (error status, notice) when a read behind it failed."""
        try:
            return await _company_files_section(token, **section_kwargs)
        except APIError as e:
            return files_error(t("msg.files_load_failed", detail=str(e.detail)), e.status)

    # Company files live as the first tab on the Company Details page (loaded via the _section route
    # below + the POST upload route), so there is no standalone page.

    attachment_sender("/finance/company-files", "manage_company_settings")
    @app.post("/finance/company-files")
    async def company_files_upload(request: Request):
        """Dropzone upload from the Company Files page: store the file on the self-contact so it appears
        both here and in the company's customer/vendor entries. Returns the refreshed aggregated section.
        The caller is judged by the check named for this page above, the one run before the body."""
        if (r := await upload_sender_of(request.url.path)(request)):
            return r
        token = _token(request)
        form = await request.form()
        file = form.get("file")
        if file is None or not hasattr(file, "read"):
            return files_error(t("msg.no_file_provided"))
        try:
            sid = await _resolve_self_contact_id(token)
            if sid:
                content = await file.read()
                filename = getattr(file, "filename", "upload")
                content_type = getattr(file, "content_type", "application/octet-stream") or "application/octet-stream"
                await api.upload_contact_file(token, sid, content, filename, content_type,
                                              str(form.get("description", "")).strip(),
                                              str(form.get("document_tag", "")).strip())
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return await _company_files_reply(token)

    @app.get("/finance/company-files/_section")
    async def company_files_section(request: Request, page: int = 1, sort_dir: str = "desc",
                                    tag_filter: str = "", date_from: str = "", date_to: str = "", search: str = ""):
        token = _token(request)
        if not token:
            return files_session_expired()
        return await _company_files_reply(token, page=page, sort_dir=sort_dir, tag_filter=tag_filter,
                                            date_from=date_from, date_to=date_to, search=search)

    # ── Tab routes ────────────────────────────────────────────────────────

    @app.get("/contacts/{contact_id}/tab/documents")
    async def contact_tab_documents(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            docs_resp = await api.list_contact_docs(token, contact_id, {"limit": 999})
            docs = docs_resp.get("items", []) if isinstance(docs_resp, dict) else docs_resp
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            return files_error_block(t("msg.documents_load_failed", detail=str(e.detail)), e.status)
        cid = contact.get("entity_id") or contact.get("id") or contact_id
        # The company self-contact has its own Files tab, so its Documents tab is docs-only (no dup files).
        return _documents_tab(docs, contact, cid, show_files=not contact.get("is_self"))

    @app.get("/contacts/{contact_id}/tab/files")
    async def contact_tab_files(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        try:
            contact = await api.get_contact(token, contact_id)
            docs = await _contact_docs(token, contact_id)
            company = await api.get_company(token) if contact.get("is_self") else {}
        except APIError as e:
            return files_error(t("msg.files_load_failed", detail=str(e.detail)), e.status)
        return _files_section(contact, contact_id, docs,
                              read_only=_identity_read_only(contact, company))

    @app.get("/contacts/{contact_id}/tab/notes")
    async def contact_tab_notes(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        notes = await api.list_contact_notes(token, contact_id)
        tz = await _company_timezone(token)
        try:
            contact = await api.get_contact(token, contact_id)
            company = await api.get_company(token) if contact.get("is_self") else {}
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        return _notes_tab(contact_id, notes, tz, read_only=_identity_read_only(contact, company))

    @app.get("/contacts/{contact_id}/tab/activity")
    async def contact_tab_activity(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        ledger_resp, company = await _asyncio.gather(
            api.list_ledger(token, {"entity_id": contact_id, "limit": 10}), api.get_company(token))
        ledger = ledger_resp.get("items", []) if isinstance(ledger_resp, dict) else []
        return _contact_ledger_table(ledger, can_open(company, "celerp-docs"))

    # ── Notes routes ─────────────────────────────────────────────────────

    @app.post("/contacts/{contact_id}/notes")
    async def contact_add_note(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        text = str(form.get("note", "")).strip()
        if text:
            try:
                await api.add_contact_note(token, contact_id, {"note": text})
            except APIError as e:
                return P(str(e.detail), cls="cell-error")
        notes = await api.list_contact_notes(token, contact_id)
        tz = await _company_timezone(token)
        return _notes_tab(contact_id, notes, tz)

    @app.get("/contacts/{contact_id}/notes/{note_id}/edit")
    async def contact_note_edit_form(request: Request, contact_id: str, note_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        notes = await api.list_contact_notes(token, contact_id)
        note = next((n for n in notes if (n.get("note_id") or n.get("id")) == note_id), {})
        return _shared_note_edit_form(
            note_id=note_id,
            current_text=note.get("note", ""),
            save_url=f"/contacts/{contact_id}/notes/{note_id}",
            cancel_url=f"/contacts/{contact_id}/tab/notes",
            refresh_target="#tab-content",
        )

    @app.patch("/contacts/{contact_id}/notes/{note_id}")
    async def contact_edit_note(request: Request, contact_id: str, note_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        text = str(form.get("note", "")).strip()
        if text:
            try:
                await api.update_contact_note(token, contact_id, note_id, {"note": text})
            except APIError as e:
                return P(str(e.detail), cls="cell-error")
        notes = await api.list_contact_notes(token, contact_id)
        tz = await _company_timezone(token)
        return _notes_tab(contact_id, notes, tz)

    @app.delete("/contacts/{contact_id}/notes/{note_id}")
    async def contact_delete_note(request: Request, contact_id: str, note_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            await api.delete_contact_note(token, contact_id, note_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        notes = await api.list_contact_notes(token, contact_id)
        tz = await _company_timezone(token)
        return _notes_tab(contact_id, notes, tz)

    # ── Address routes ────────────────────────────────────────────────────

    async def _company_settings(token: str) -> dict:
        return (await api.get_company(token)).get("settings") or {}

    async def _address_book(token: str, contact_id: str) -> tuple[dict, dict]:
        """The contact and the company settings its address book is drawn with."""
        return await api.get_contact(token, contact_id), await _company_settings(token)

    @app.get("/contacts/{contact_id}/addresses/new")
    async def contact_address_new_form(request: Request, contact_id: str):
        addr_type = request.query_params.get("type", "billing")
        if addr_type not in ("billing", "shipping"):
            addr_type = "billing"
        target_div = f"addr-new-{addr_type}"
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        settings = await _company_settings(token)
        return Div(
            Form(
                Div(
                    Div(Label(t("label.line_1"), cls="form-label"), Input(type="text", name="line1", cls="form-input"), cls="form-group"),
                    Div(Label(t("label.line_2"), cls="form-label"), Input(type="text", name="line2", cls="form-input"), cls="form-group"),
                    cls="form-row",
                ),
                Div(
                    Div(Label(t("label.city"), cls="form-label"), Input(type="text", name="city", cls="form-input"), cls="form-group"),
                    Div(Label(t("label.state"), cls="form-label"), Input(type="text", name="state", cls="form-input"), cls="form-group"),
                    _subdivision_group({}, settings),
                    Div(Label(t("label.postal_code"), cls="form-label"), Input(type="text", name="postal_code", cls="form-input"), cls="form-group"),
                    Div(Label(t("label.country"), cls="form-label"), Input(type="text", name="country", cls="form-input"), cls="form-group"),
                    Div(Label(t("label.attn"), cls="form-label"), Input(type="text", name="attn", placeholder=t("contacts.attn_placeholder"), cls="form-input"), cls="form-group"),
                    cls="form-row",
                ),
                Input(type="hidden", name="address_type", value=addr_type),
                Div(Label(t("label.default_address"), cls="form-label"),
                    Input(type="checkbox", name="is_default", value="true", cls="form-checkbox"),
                    cls="form-group form-group--inline"),
                Div(
                    Button(t("btn.save"), type="submit", cls="btn btn--primary btn--sm"),
                    Button(t("btn.cancel"), type="button", cls="btn btn--secondary btn--sm", onclick=call("celerpClear", target_div)),
                    cls="form-row",
                ),
                hx_post=f"/contacts/{contact_id}/addresses",
                hx_target="#addresses-section",
                hx_swap="outerHTML",
                hx_trigger="submit",
            ),
            cls="inline-form",
        )

    async def _save_address(request: Request, contact_id: str, save):
        """The address form saved through ``save(token, data, form)`` and the address section
        drawn again, or the cell error to show instead."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        data = {k: str(form.get(k, "")).strip() for k in _ADDRESS_FORM_FIELDS}
        data = {k: v for k, v in data.items() if v}
        is_default = str(form.get("is_default", "")).strip().lower() in ("true", "on", "1")
        data["is_default"] = is_default
        try:
            await save(token, data, form)
            contact, settings = await _address_book(token, contact_id)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        return _addresses_section(contact, settings), _contact_info_card(contact, oob=True)

    @app.post("/contacts/{contact_id}/addresses")
    async def contact_address_create(request: Request, contact_id: str):
        return await _save_address(request, contact_id, lambda token, data, form: api.add_contact_address(
            token, contact_id, data))

    @app.get("/contacts/{contact_id}/addresses/{address_id}/edit")
    async def contact_address_edit_form(request: Request, contact_id: str, address_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        contact, settings = await _address_book(token, contact_id)
        addresses = list(contact.get("addresses") or [])
        addr = next((a for a in addresses if str(a.get("address_id", "")) == address_id), {})
        return Div(
            Form(
                Div(
                    Div(Label(t("label.line_1"), cls="form-label"), Input(type="text", name="line1", value=addr.get("line1", ""), cls="form-input"), cls="form-group"),
                    Div(Label(t("label.line_2"), cls="form-label"), Input(type="text", name="line2", value=addr.get("line2", ""), cls="form-input"), cls="form-group"),
                    cls="form-row",
                ),
                Div(
                    Div(Label(t("label.city"), cls="form-label"), Input(type="text", name="city", value=addr.get("city", ""), cls="form-input"), cls="form-group"),
                    Div(Label(t("label.state"), cls="form-label"), Input(type="text", name="state", value=addr.get("state", ""), cls="form-input"), cls="form-group"),
                    _subdivision_group(addr, settings),
                    Div(Label(t("label.postal_code"), cls="form-label"), Input(type="text", name="postal_code", value=addr.get("postal_code", ""), cls="form-input"), cls="form-group"),
                    Div(Label(t("label.country"), cls="form-label"), Input(type="text", name="country", value=addr.get("country", ""), cls="form-input"), cls="form-group"),
                    Div(Label(t("label.attn"), cls="form-label"), Input(type="text", name="attn", value=addr.get("attn", ""), placeholder=t("contacts.attn_placeholder"), cls="form-input"), cls="form-group"),
                    cls="form-row",
                ),
                Div(Label(t("label.default_address"), cls="form-label"),
                    Input(type="checkbox", name="is_default", value="true",
                          checked=bool(addr.get("is_default")), cls="form-checkbox"),
                    cls="form-group form-group--inline"),
                Div(
                    Button(t("btn.save"), type="submit", cls="btn btn--primary btn--sm"),
                    Button(t("btn.cancel"), type="button", cls="btn btn--secondary btn--sm",
                           onclick=call("celerpLoad", f"/contacts/{contact_id}/addresses/section",
                                        "#addresses-section")),
                    cls="form-row",
                ),
                hx_patch=f"/contacts/{contact_id}/addresses/{address_id}",
                hx_target="#addresses-section",
                hx_swap="outerHTML",
                hx_trigger="submit",
            ),
            cls="inline-form", id=f"addr-{address_id.replace(':', '-')}",
        )

    @app.patch("/contacts/{contact_id}/addresses/{address_id}")
    async def contact_address_update(request: Request, contact_id: str, address_id: str):
        # An emptied region picker clears the stored code.
        return await _save_address(request, contact_id, lambda token, data, form: api.update_contact_address(
            token, contact_id, address_id, {**data, "subdivision": str(form.get("subdivision", "")).strip()}))

    @app.delete("/contacts/{contact_id}/addresses/{address_id}")
    async def contact_address_delete(request: Request, contact_id: str, address_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        contact = await api.get_contact(token, contact_id)
        # Never delete the primary address - the contact (incl. the company self-contact) must always keep
        # a primary billing address. The UI hides the delete button on it; this guards the route too.
        target = next((a for a in (contact.get("addresses") or []) if str(a.get("address_id", "")) == address_id), None)
        if target is not None and target.get("is_default"):
            return P(t("contacts.primary_delete_guard"), cls="cell-error")
        try:
            await api.remove_contact_address(token, contact_id, address_id)
            contact, settings = await _address_book(token, contact_id)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        return _addresses_section(contact, settings), _contact_info_card(contact, oob=True)

    # ── People routes ─────────────────────────────────────────────────────

    @app.get("/contacts/{contact_id}/addresses/section")
    async def contact_addresses_section(request: Request, contact_id: str):
        """Re-render just the addresses section (used by cancel buttons in edit forms)."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        contact, settings = await _address_book(token, contact_id)
        return _addresses_section(contact, settings)

    @app.post("/contacts/{contact_id}/addresses/{address_id}/make-primary")
    async def contact_address_make_primary(request: Request, contact_id: str, address_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            await api.update_contact_address(token, contact_id, address_id, {"is_default": True})
            contact, settings = await _address_book(token, contact_id)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        return _addresses_section(contact, settings), _contact_info_card(contact, oob=True)

    @app.get("/contacts/{contact_id}/people/new")
    async def contact_person_new_form(request: Request, contact_id: str):
        return Div(
            Form(
                Div(
                    Div(Label(t("th.name"), cls="form-label"), Input(type="text", name="name", cls="form-input", required=True), cls="form-group"),
                    Div(Label(t("th.role"), cls="form-label"), Input(type="text", name="role", placeholder=t("contacts.role_placeholder"), cls="form-input"), cls="form-group"),
                    Div(Label(t("th.email"), cls="form-label"), Input(type="email", name="email", cls="form-input"), cls="form-group"),
                    cls="form-row",
                ),
                Div(
                    Div(Label(t("th.phone"), cls="form-label"), Input(type="text", name="phone", cls="form-input"), cls="form-group"),
                    Div(Label(Input(type="checkbox", name="is_primary", value="true"), " " + t("contacts.primary_contact")), cls="form-group"),
                    cls="form-row",
                ),
                Div(
                    Button(t("btn.save"), type="submit", cls="btn btn--primary btn--sm"),
                    Button(t("btn.cancel"), type="button", cls="btn btn--secondary btn--sm", onclick="this.closest('.inline-form').remove()"),
                    cls="form-row",
                ),
                hx_post=f"/contacts/{contact_id}/people",
                hx_target="#people-section",
                hx_swap="outerHTML",
            ),
            cls="inline-form",
        )

    @app.post("/contacts/{contact_id}/people")
    async def contact_person_create(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        data = {k: str(form.get(k, "")).strip() for k in ("name", "role", "email", "phone")}
        data = {k: v for k, v in data.items() if v}
        if form.get("is_primary"):
            data["is_primary"] = True
        try:
            await api.add_contact_person(token, contact_id, data)
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        people = _people_section(contact)
        if form.get("is_primary"):
            info_card = _contact_info_card(contact)
            info_card.attrs["hx-swap-oob"] = "outerHTML:#contact-info-card"
            return Div(people, info_card)
        return people

    @app.get("/contacts/{contact_id}/people/{person_id}/edit")
    async def contact_person_edit_form(request: Request, contact_id: str, person_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        contact = await api.get_contact(token, contact_id)
        people = list(contact.get("people") or [])
        person = next((p for p in people if str(p.get("person_id", "")) == person_id), {})
        return Div(
            Form(
                Div(
                    Div(Label(t("th.name"), cls="form-label"), Input(type="text", name="name", value=person.get("name", ""), cls="form-input", required=True), cls="form-group"),
                    Div(Label(t("th.role"), cls="form-label"), Input(type="text", name="role", value=person.get("role", ""), cls="form-input"), cls="form-group"),
                    Div(Label(t("th.email"), cls="form-label"), Input(type="email", name="email", value=person.get("email", ""), cls="form-input"), cls="form-group"),
                    cls="form-row",
                ),
                Div(
                    Div(Label(t("th.phone"), cls="form-label"), Input(type="text", name="phone", value=person.get("phone", ""), cls="form-input"), cls="form-group"),
                    Div(Label(Input(type="checkbox", name="is_primary", value="true", checked=bool(person.get("is_primary"))), " " + t("contacts.primary_contact")), cls="form-group"),
                    cls="form-row",
                ),
                Div(
                    Button(t("btn.save"), type="submit", cls="btn btn--primary btn--sm"),
                    Button(t("btn.cancel"), type="button", cls="btn btn--secondary btn--sm", onclick="location.reload()"),
                    cls="form-row",
                ),
                hx_patch=f"/contacts/{contact_id}/people/{person_id}",
                hx_target="#people-section",
                hx_swap="outerHTML",
            ),
            cls="inline-form", id=f"person-{person_id}",
        )

    @app.patch("/contacts/{contact_id}/people/{person_id}")
    async def contact_person_update(request: Request, contact_id: str, person_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        data = {k: str(form.get(k, "")).strip() for k in ("name", "role", "email", "phone")}
        data = {k: v for k, v in data.items() if v}
        data["is_primary"] = bool(form.get("is_primary"))
        try:
            await api.update_contact_person(token, contact_id, person_id, data)
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        people = _people_section(contact)
        if data["is_primary"]:
            info_card = _contact_info_card(contact)
            info_card.attrs["hx-swap-oob"] = "outerHTML:#contact-info-card"
            return Div(people, info_card)
        return people

    @app.delete("/contacts/{contact_id}/people/{person_id}")
    async def contact_person_delete(request: Request, contact_id: str, person_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            await api.remove_contact_person(token, contact_id, person_id)
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        return _people_section(contact)

    @app.get("/contacts/{contact_id}/field/{field}/edit")
    async def contact_field_edit(request: Request, contact_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            _settings = (await api.get_company(token)).get("settings") or {}
        except APIError as e:
            api.raise_if_signed_out(e)
            _settings = {}
        if not role_has_permission(_settings, _get_role(request), "edit_contacts"):
            # Without the edit permission, return the display state instead of an
            # input (a role granted the write in the matrix keeps its input).
            return await contact_field_display(request, contact_id, field)
        try:
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(e.detail, cls="cell-error")
        if field not in _EDITABLE:
            return P(t("label.not_editable"), cls="cell-error")

        val = str(contact.get(field, "") or "")
        restore = {"url": f"/contacts/{contact_id}/field/{field}/display"}
        _esc_js = call("celerpCellKey", THIS, EVENT, restore)

        if field == "contact_type":
            input_el = Select(
                Option(display_enum("customer", "contact_type"), value="customer", selected=val == "customer"),
                Option(display_enum("vendor", "contact_type"), value="vendor", selected=val == "vendor"),
                Option(display_enum("both", "contact_type"), value="both", selected=val == "both"),
                name="value",
                hx_patch=f"/contacts/{contact_id}/field/{field}",
                hx_target="closest td", hx_swap="outerHTML", hx_trigger="change",
                cls="cell-input cell-input--select", autofocus=True,
                onkeydown=_esc_js,
            )
        elif field == "price_list":
            try:
                price_lists = await api.get_price_lists(token)
            except APIError as e:
                api.raise_if_signed_out(e)
                price_lists = []
            pl_names = [pl.get("name", "") for pl in price_lists]
            input_el = Select(
                Option(t("label._company_default"), value=""),
                *[Option(name, value=name, selected=(name == val)) for name in pl_names],
                name="value",
                hx_patch=f"/contacts/{contact_id}/field/{field}",
                hx_target="closest td", hx_swap="outerHTML", hx_trigger="change",
                cls="cell-input cell-input--select", autofocus=True,
                onkeydown=_esc_js,
            )
        elif field == "document_language":
            # Empty is the company's document language.
            return Td(
                searchable_select(
                    "value", [("", t("contacts.company_default")), *language_options()], value=val,
                    aria_label=t("label.document_language"), autofocus=True,
                    hx_patch=f"/contacts/{contact_id}/field/{field}",
                    hx_target="closest td", hx_swap="outerHTML", hx_trigger="change",
                ),
                cls="cell cell--editing",
            )
        elif field == "payment_terms":
            try:
                terms = await api.get_payment_terms(token)
            except APIError as e:
                api.raise_if_signed_out(e)
                terms = []
            term_names = [term.get("name", "") for term in terms]
            input_el = Select(
                Option(t("contacts.select_prompt"), value=""),
                *[Option(name, value=name, selected=(name == val)) for name in term_names],
                Option(t("label._add_new"), value="__add_new__"),
                name="value",
                hx_patch=f"/contacts/{contact_id}/field/{field}",
                hx_target="closest td", hx_swap="outerHTML", hx_trigger="change",
                cls="cell-input cell-input--select", autofocus=True,
                onkeydown=_esc_js,
                onchange="if(this.value==='__add_new__'){celerpGo('/settings/contacts?tab=payment-terms');return false;}",
            )
        elif field == "phone":
            return phone_input_td(
                value=val,
                patch_url=f"/contacts/{contact_id}/field/phone",
                cancel_url=f"/contacts/{contact_id}/field/phone/display",
                field_id="contact-phone",
            )
        elif field == "currency":
            return currency_combobox_td(
                value=val,
                hidden_id="contact-currency-input",
                patch_url=f"/contacts/{contact_id}/field/currency",
                cancel_url=f"/contacts/{contact_id}/field/currency/display",
            )
        else:
            # Guard: ignore blur within 350ms of mount so the opening click's
            # own mouseup cannot close the editor at once.
            input_el = Input(
                type="number" if field == "credit_limit" else "text",
                name="value", value=val,
                id=f"edit-{field}",
                cls="cell-input", autofocus=True,
                onkeydown=call("celerpCellKey", THIS, EVENT, {**restore, "enter": "blur"}),
            )
            blur_guard_js = Script(call("celerpCellSaveOnBlur", f"edit-{field}", f"/contacts/{contact_id}/field/{field}"))
            return Td(input_el, blur_guard_js, cls="cell cell--editing")
        return Td(input_el, cls="cell cell--editing")

    @app.get("/contacts/{contact_id}/field/{field}/display")
    async def contact_field_display(request: Request, contact_id: str, field: str):
        """Return the read-only display cell (used by ESC cancel)."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        return _contact_display_cell(contact_id, field, contact.get(field))

    @app.patch("/contacts/{contact_id}/field/{field}")
    async def contact_field_patch(request: Request, contact_id: str, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        value = str(form.get("value", ""))
        if field not in _EDITABLE:
            return P(t("label.not_editable"), cls="cell-error")
        # A withdrawn currency the contact already has may be saved unchanged; the API refuses moving to one.
        if field == "currency" and value and value not in KNOWN_CURRENCY_CODES:
            return P(t("contacts.invalid_currency", code=value), cls="cell-error")
        try:
            data = {field: api.typed_amount(value) if field == "credit_limit" and value
                    else (value or None) if field == "document_language" else value}
            await api.patch_contact(token, contact_id, data)
        except APIError as e:
            api.raise_if_signed_out(e)
            refused = str(e.detail)
        except ValueError:  # a credit limit typed as text that is no number
            refused = t("acct.err_not_a_number", where=t("label.credit_limit"), value=value)
        else:
            refused = None
        try:
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        cell = _contact_display_cell(contact_id, field, contact.get(field))
        if refused is not None:
            # The stored value stays in the cell and the reason shows as a toast.
            return html_response(cell, headers=toast_header(refused, "error"))
        if field == "name":
            # The page's heading and breadcrumb carry the name too (absent on Company Details).
            name = contact.get("name") or ""
            return cell, Span(name, id="contact-name-title", hx_swap_oob="true"), Span(name, id="contact-name-crumb", hx_swap_oob="true")
        return cell

    # ── Tax numbers: one click-to-edit row per dated number ──────────────
    # Every save sends the whole list with the fingerprint of the list it was edited from, so a
    # save made on a list someone else changed since is refused; the section is then re-read and
    # swapped in whole, with the refusal as a toast.

    async def _tax_ids_state(request: Request, token: str, contact_id: str) -> tuple[dict, dict, bool] | FT:
        """(contact, company settings, read only), or the cell-error paragraph to show instead."""
        try:
            contact = await api.get_contact(token, contact_id)
            company = await api.get_company(token)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        settings = company.get("settings") or {}
        read_only = (not role_has_permission(settings, _get_role(request), "edit_contacts")
                     or _identity_read_only(contact, company))
        return contact, settings, read_only

    async def _tax_ids_reply(request: Request, token: str, contact_id: str, *, adding: bool = False,
                             refused: str | None = None):
        state = await _tax_ids_state(request, token, contact_id)
        if not isinstance(state, tuple):
            return state
        contact, settings, read_only = state
        headers = {"HX-Retarget": "#tax-ids-section", "HX-Reswap": "outerHTML"}
        if refused is not None:
            headers |= toast_header(refused, "error")
        return html_response(_tax_ids_section(contact, settings, read_only=read_only, adding=adding),
                             headers=headers)

    async def _save_tax_ids(request: Request, token: str, contact: dict, rows: list[dict], fingerprint: str):
        cid = contact.get("entity_id") or contact.get("id") or ""
        try:
            await api.patch_contact(token, cid, {"tax_ids": {
                "old": contact.get("tax_ids") or [], "new": rows, "old_fingerprint": fingerprint}})
        except APIError as e:
            api.raise_if_signed_out(e)
            return await _tax_ids_reply(request, token, cid, refused=str(e.detail))
        return await _tax_ids_reply(request, token, cid)

    @app.get("/contacts/{contact_id}/tax-ids/_section")
    async def tax_ids_section(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        return await _tax_ids_reply(request, token, contact_id, adding=request.query_params.get("adding") == "1")

    @app.get("/contacts/{contact_id}/tax-ids/{idx}/{field}/edit")
    async def tax_id_edit(request: Request, contact_id: str, idx: int, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        state = await _tax_ids_state(request, token, contact_id)
        if not isinstance(state, tuple):
            return state
        contact, settings, read_only = state
        rows = contact.get("tax_ids") or []
        if field not in _TAX_ID_FIELDS or not 0 <= idx < len(rows):
            return P(t("error.invalid_value"), cls="cell-error")
        if read_only:
            return await tax_id_display(request, contact_id, idx, field)
        return _tax_id_editor(contact_id, idx, field, rows[idx], settings)

    @app.get("/contacts/{contact_id}/tax-ids/{idx}/{field}/display")
    async def tax_id_display(request: Request, contact_id: str, idx: int, field: str):
        """The display cell again (the Escape cancel handler); Escape on a new row drops the row."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        state = await _tax_ids_state(request, token, contact_id)
        if not isinstance(state, tuple):
            return state
        contact, settings, read_only = state
        rows = contact.get("tax_ids") or []
        if field not in _TAX_ID_FIELDS or not 0 <= idx < len(rows):
            return await _tax_ids_reply(request, token, contact_id)
        messages = contact.get("tax_id_messages") or []
        return _tax_id_cell(contact_id, idx, field, rows[idx], settings,
                            messages[idx] if idx < len(messages) else None, read_only=read_only)

    @app.patch("/contacts/{contact_id}/tax-ids/{idx}/{field}")
    async def tax_id_patch(request: Request, contact_id: str, idx: int, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        value = str(form.get("value", "")).strip()
        state = await _tax_ids_state(request, token, contact_id)
        if not isinstance(state, tuple):
            return state
        contact, settings, _ = state
        rows = [dict(r) for r in contact.get("tax_ids") or []]
        if field not in _TAX_ID_FIELDS or not 0 <= idx <= len(rows) or (idx == len(rows) and field != "number"):
            return P(t("error.invalid_value"), cls="cell-error")
        if idx == len(rows):
            rows.append({"scheme": default_scheme(settings), "number": value, "label": "", "valid_from": None})
        else:
            rows[idx][field] = (value or None) if field == "valid_from" else value
        return await _save_tax_ids(request, token, contact, rows, str(form.get("fingerprint", "")))

    @app.post("/contacts/{contact_id}/tax-ids/{idx}/remove")
    async def tax_id_remove(request: Request, contact_id: str, idx: int):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        state = await _tax_ids_state(request, token, contact_id)
        if not isinstance(state, tuple):
            return state
        contact = state[0]
        rows = [dict(r) for r in contact.get("tax_ids") or []]
        if not 0 <= idx < len(rows):
            return P(t("error.invalid_value"), cls="cell-error")
        rows.pop(idx)
        return await _save_tax_ids(request, token, contact, rows, str(form.get("fingerprint", "")))

    @app.post("/contacts/{contact_id}/tags/add")
    async def contact_add_tag(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        tag = str(form.get("tag", "")).strip()
        if not tag:
            contact = await api.get_contact(token, contact_id)
            try:
                vocab = await api.get_contact_tags_vocabulary(token)
            except Exception:
                vocab = []
            return _contact_tags_section(contact, vocab)
        try:
            # Auto-add to vocabulary if not already present
            try:
                vocab = await api.get_contact_tags_vocabulary(token)
            except Exception:
                vocab = []
            if not any(item.get("name") == tag for item in vocab):
                vocab.append({"name": tag, "color": None, "category": None})
                try:
                    await api.patch_contact_tags_vocabulary(token, vocab)
                except Exception:
                    pass  # Non-critical: tag still gets added to contact
            await api.add_contact_tags(token, contact_id, [tag])
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        return _contact_tags_section(contact, vocab)

    @app.post("/contacts/{contact_id}/tags/remove")
    async def contact_remove_tag(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        form = await request.form()
        tag = str(form.get("tag", "")).strip()
        try:
            contact = await api.get_contact(token, contact_id)
            current_tags = list(contact.get("tags") or [])
            remaining = [item for item in current_tags if item != tag]
            await api.patch_contact(token, contact_id, {"tags": remaining})
            contact = await api.get_contact(token, contact_id)
        except APIError as e:
            return P(str(e.detail), cls="cell-error")
        try:
            vocab = await api.get_contact_tags_vocabulary(token)
        except Exception:
            vocab = []
        return _contact_tags_section(contact, vocab)

    # ── File routes ───────────────────────────────────────────────────────

    attachment_sender("/contacts/{contact_id}/files", "edit_contacts")
    @app.post("/contacts/{contact_id}/files")
    async def contact_upload_file(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        file = form.get("file")
        if not file or not hasattr(file, "read"):
            return files_error(t("msg.no_file_provided"))
        description = str(form.get("description", "")).strip()
        document_tag = str(form.get("document_tag", "")).strip()
        content = await file.read()
        filename = getattr(file, "filename", "upload")
        content_type = getattr(file, "content_type", "application/octet-stream") or "application/octet-stream"
        try:
            await api.upload_contact_file(token, contact_id, content, filename, content_type, description, document_tag)
            contact = await api.get_contact(token, contact_id)
            docs = await _contact_docs(token, contact_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _files_section(contact, contact_id, docs)

    @app.delete("/contacts/{contact_id}/files/{file_id}")
    async def contact_delete_file(request: Request, contact_id: str, file_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        try:
            await api.delete_contact_file(token, contact_id, file_id)
            contact = await api.get_contact(token, contact_id)
            docs = await _contact_docs(token, contact_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _files_section(contact, contact_id, docs)

    @app.post("/contacts/{contact_id}/files/{file_id}/tag")
    async def contact_tag_file(request: Request, contact_id: str, file_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        document_tag = str(form.get("document_tag", "")).strip()
        try:
            await api.tag_contact_file(token, contact_id, file_id, document_tag)
            contact = await api.get_contact(token, contact_id)
            docs = await _contact_docs(token, contact_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _files_section(contact, contact_id, docs)

    @app.post("/contacts/{contact_id}/files/{file_id}/description")
    async def contact_patch_file_description(request: Request, contact_id: str, file_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        form = await request.form()
        description = str(form.get("description", "")).strip()
        try:
            await api.patch_contact_file_description(token, contact_id, file_id, description)
            contact = await api.get_contact(token, contact_id)
            docs = await _contact_docs(token, contact_id)
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _files_section(contact, contact_id, docs)

    @app.get("/contacts/{contact_id}/files/_section")
    async def contact_files_section(request: Request, contact_id: str):
        token = _token(request)
        if not token:
            return files_session_expired()
        qp = request.query_params
        try:
            contact = await api.get_contact(token, contact_id)
            docs = await _contact_docs(token, contact_id)
            company = await api.get_company(token) if contact.get("is_self") else {}
        except APIError as e:
            return files_error(str(e.detail), e.status)
        return _files_section(contact, contact_id, docs,
            read_only=_identity_read_only(contact, company),
            page=int(qp.get("page", "1") or "1"),
            sort_dir=qp.get("sort_dir", "desc"),
            tag_filter=qp.get("tag_filter", ""),
            date_from=qp.get("date_from", ""),
            date_to=qp.get("date_to", ""),
            search=qp.get("search", ""),
        )

    @app.get("/contacts/{contact_id}/files/{file_id}/download")
    async def contact_download_file(request: Request, contact_id: str, file_id: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            resp = await api.download_contact_file(token, contact_id, file_id)
        except APIError as e:
            return api.refusal_response(e)
        content_type = resp.headers.get("content-type", "application/octet-stream")
        from starlette.responses import Response as _R
        return _R(
            content=resp.content,
            media_type=inert_media_type(content_type),
            headers={"Content-Disposition": api.file_disposition(resp, "attachment")},
        )

    # ── CSV export for contacts ───────────────────────────────────────────

    @app.get("/contacts/customers/export/csv")
    async def customers_export_csv(request: Request):
        qs = request.query_params
        selected_qs = "&".join(f"selected={v}" for v in qs.getlist("selected"))
        base = "/crm/export/csv?contact_type=customer"
        return RedirectResponse(base + ("&" + selected_qs if selected_qs else ""), status_code=302)

    @app.get("/contacts/vendors/export/csv")
    async def vendors_export_csv(request: Request):
        qs = request.query_params
        selected_qs = "&".join(f"selected={v}" for v in qs.getlist("selected"))
        base = "/crm/export/csv?contact_type=vendor"
        return RedirectResponse(base + ("&" + selected_qs if selected_qs else ""), status_code=302)

    # ── Backward compat: /crm redirects ──────────────────────────────────

    @app.get("/crm")
    async def crm_redirect(request: Request):
        return RedirectResponse("/contacts/customers", status_code=302)

    @app.get("/crm/new")
    async def crm_new_redirect(request: Request):
        return RedirectResponse("/contacts/customers", status_code=302)

    @app.get("/crm/search")
    async def crm_search_redirect(request: Request):
        q = request.query_params.get("q", "")
        return RedirectResponse(f"/contacts/search?q={q}", status_code=302)

    @app.get("/crm/export/csv")
    async def crm_export_csv(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        q = request.query_params.get("q", "")
        selected = request.query_params.getlist("selected")
        params: dict = {}
        if q:
            params["q"] = q
        if selected:
            params["selected"] = selected
        try:
            data = await api.export_contacts_csv(token, params)
        except APIError as e:
            return api.refusal_response(e)
        from starlette.responses import Response
        return Response(
            content=data,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=contacts.csv"},
        )

    # ── CSV import (kept at original URL for backward compat) ─────────────

    from ui.routes.csv_import import (
        finite_float,
        CsvImportSpec, discard_import_csv, resolve_import_csv, _rows_to_csv, stash_import_csv,
        upload_form as _csv_upload_form, validate_cell as _csv_validate_cell,
        stage_tabular_upload, validation_result as _csv_validation_result,
        error_report_response as _csv_error_report, apply_fixes_to_rows as _csv_apply_fixes,
        column_mapping_form as _csv_column_mapping_form,
        validate_column_mapping as _csv_validate_column_mapping,
        apply_column_mapping as _csv_apply_column_mapping,
        import_result_panel as _csv_import_result_panel,
        import_back_link as _csv_import_back_link,
        translated_labels as _csv_translated_labels,
    )

    _CONTACT_IMPORT_SPEC = CsvImportSpec(
        cols=["name", "company_name", "website", "currency", "phone", "email", "billing_address", "tax_id", "tax_ids", "credit_limit", "contact_type", "payment_terms"],
        required={"name"},
        type_map={"credit_limit": finite_float},
    )

    @app.get("/crm/import/contacts")
    async def crm_import_contacts_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        return await base_shell(
            page_header(t("contacts.import_contacts"), _csv_import_back_link("/contacts/customers")),
            _csv_upload_form(
                cols=_CONTACT_IMPORT_SPEC.cols,
                template_href="/crm/import/contacts/template",
                preview_action="/crm/import/contacts/preview",
                has_mapping=True,
            ),
            title=page_title("contacts.import_contacts"),
            nav_active="customers",
            request=request,
        )

    @app.get("/crm/import/contacts/template")
    async def crm_import_contacts_template(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        import csv, io
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=_CONTACT_IMPORT_SPEC.cols)
        writer.writeheader()
        writer.writerow({"name": "", "phone": "", "email": "", "billing_address": "", "tax_id": "", "tax_ids": "", "credit_limit": "", "contact_type": "customer", "payment_terms": ""})
        from starlette.responses import Response
        return Response(
            content=output.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=contacts_template.csv"},
        )

    @app.post("/crm/import/contacts/preview")
    async def crm_import_contacts_preview(request: Request):
        """Step 1: Upload CSV -> show column mapping form."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        form = await request.form()
        rows, csv_ref, err = await stage_tabular_upload(token, form)
        if err:
            return await base_shell(
                page_header(t("contacts.import_contacts"), _csv_import_back_link("/contacts/customers")),
                _csv_upload_form(
                    cols=_CONTACT_IMPORT_SPEC.cols,
                    template_href="/crm/import/contacts/template",
                    preview_action="/crm/import/contacts/preview",
                    has_mapping=True,
                    error=err,
                ),
                title=page_title("contacts.import_contacts"),
                nav_active="customers",
                request=request,
            )
        import csv as _csv_mod, io as _io
        cols = list(rows[0].keys()) if rows else []
        return await base_shell(
            page_header(t("contacts.import_contacts"), _csv_import_back_link("/contacts/customers")),
            _csv_column_mapping_form(
                csv_cols=cols,
                target_cols=_CONTACT_IMPORT_SPEC.cols,
                csv_ref=csv_ref,
                sample_rows=rows,
                confirm_action="/crm/import/contacts/mapped",
                back_href="/crm/import/contacts",
                required_targets=_CONTACT_IMPORT_SPEC.required,
                col_labels=_csv_translated_labels(_CONTACT_IMPORT_LABEL_KEYS),
            ),
            title=page_title("contacts.import_contacts"),
            nav_active="customers",
            request=request,
        )

    @app.post("/crm/import/contacts/mapped")
    async def crm_import_contacts_mapped(request: Request):
        """Step 2: Apply column mapping -> validate -> show preview."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        import csv as _csv_mod, io as _io
        form = await request.form()
        csv_text = await resolve_import_csv(token, form)
        if not csv_text:
            return await base_shell(
                page_header(t("contacts.import_contacts"), _csv_import_back_link("/contacts/customers")),
                _csv_upload_form(
                    cols=_CONTACT_IMPORT_SPEC.cols,
                    template_href="/crm/import/contacts/template",
                    preview_action="/crm/import/contacts/preview",
                    has_mapping=True,
                    error=t("contacts.csv_expired"),
                ),
                title=page_title("contacts.import_contacts"),
                nav_active="customers",
                request=request,
            )

        original_cols = list(_csv_mod.DictReader(_io.StringIO(csv_text)).fieldnames or [])
        mapping_errors = _csv_validate_column_mapping(form, original_cols, core_fields=set(_CONTACT_IMPORT_SPEC.cols), required_targets=_CONTACT_IMPORT_SPEC.required)
        if mapping_errors:
            csv_ref = await stash_import_csv(token, csv_text)
            rows = list(_csv_mod.DictReader(_io.StringIO(csv_text)))
            return await base_shell(
                page_header(t("contacts.import_contacts"), _csv_import_back_link("/contacts/customers")),
                _csv_column_mapping_form(
                    csv_cols=original_cols,
                    target_cols=_CONTACT_IMPORT_SPEC.cols,
                    csv_ref=csv_ref,
                    sample_rows=rows,
                    confirm_action="/crm/import/contacts/mapped",
                    back_href="/crm/import/contacts",
                    required_targets=_CONTACT_IMPORT_SPEC.required,
                    col_labels=_csv_translated_labels(_CONTACT_IMPORT_LABEL_KEYS),
                    errors=mapping_errors,
                    form_values=dict(form),
                ),
                title=page_title("contacts.import_contacts"),
                nav_active="customers",
                request=request,
            )

        remapped_csv, remapped_cols = _csv_apply_column_mapping(form, csv_text)
        csv_ref = await stash_import_csv(token, remapped_csv)
        rows = list(_csv_mod.DictReader(_io.StringIO(remapped_csv)))
        cols = remapped_cols or (list(rows[0].keys()) if rows else _CONTACT_IMPORT_SPEC.cols)

        return await base_shell(
            page_header(t("contacts.import_contacts"), _csv_import_back_link("/contacts/customers")),
            _csv_validation_result(
                col_labels=_csv_translated_labels(_CONTACT_IMPORT_LABEL_KEYS),
                csv_ref=csv_ref,
                rows=rows,
                cols=cols,
                validate=lambda c, v, r: _csv_validate_cell(_CONTACT_IMPORT_SPEC, c, v),
                confirm_action="/crm/import/contacts/confirm",
                error_report_action="/crm/import/contacts/errors",
                back_href="/crm/import/contacts",
                revalidate_action="/crm/import/contacts/revalidate",
                has_mapping=True,
            ),
            title=page_title("contacts.import_contacts"),
            nav_active="customers",
            request=request,
        )

    @app.post("/crm/import/contacts/revalidate")
    async def crm_import_contacts_revalidate(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        import csv as _csv_mod, io as _io
        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        if not csv_data:
            return _csv_upload_form(
                cols=_CONTACT_IMPORT_SPEC.cols, template_href="/crm/import/contacts/template",
                preview_action="/crm/import/contacts/preview",
                has_mapping=True,
                error=t("contacts.csv_expired"),
            )
        rows = list(_csv_mod.DictReader(_io.StringIO(csv_data)))
        cols = list(rows[0].keys()) if rows else _CONTACT_IMPORT_SPEC.cols
        rows = _csv_apply_fixes(form, rows, cols)
        csv_ref = await stash_import_csv(token, _rows_to_csv(rows, cols))
        return _csv_validation_result(
            col_labels=_csv_translated_labels(_CONTACT_IMPORT_LABEL_KEYS),
            csv_ref=csv_ref,
            rows=rows, cols=cols,
            validate=lambda c, v, r: _csv_validate_cell(_CONTACT_IMPORT_SPEC, c, v),
            confirm_action="/crm/import/contacts/confirm",
            error_report_action="/crm/import/contacts/errors",
            back_href="/crm/import/contacts",
            revalidate_action="/crm/import/contacts/revalidate",
            has_mapping=True,
        )

    @app.post("/crm/import/contacts/errors")
    async def crm_import_contacts_errors(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        import csv as _csv_mod, io as _io
        form = await request.form()
        rows = list(_csv_mod.DictReader(_io.StringIO(await resolve_import_csv(token, form))))
        cols = list(rows[0].keys()) if rows else _CONTACT_IMPORT_SPEC.cols
        return _csv_error_report(rows, cols, lambda c, v: _csv_validate_cell(_CONTACT_IMPORT_SPEC, c, v), "contacts_errors.csv")

    @app.post("/crm/import/contacts/confirm")
    async def crm_import_contacts_confirm(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)

        import csv, io, uuid
        from celerp_contacts.services import contact_import_identity

        form = await request.form()
        csv_data = await resolve_import_csv(token, form)
        rows = list(csv.DictReader(io.StringIO(csv_data)))

        records: list[dict] = []
        refused: list[str] = []
        for r in rows:
            name = str(r.get("name", "")).strip()
            if not name:
                continue
            email = str(r.get("email", "")).strip()
            phone = str(r.get("phone", "")).strip()

            data = {
                "name": name,
                "email": email or None,
                "phone": phone or None,
                "company_name": str(r.get("company_name", "")).strip() or None,
                "website": str(r.get("website", "")).strip() or None,
                "currency": str(r.get("currency", "")).strip() or None,
                "billing_address": str(r.get("billing_address", "")).strip() or None,
                "tax_id": str(r.get("tax_id", "")).strip() or None,
                "tax_ids": str(r.get("tax_ids", "")).strip() or None,
                "contact_type": str(r.get("contact_type", "")).strip() or None,
                "payment_terms": str(r.get("payment_terms", "")).strip() or None,
            }
            credit_limit_raw = str(r.get("credit_limit", "")).strip()
            if credit_limit_raw:
                try:
                    data["credit_limit"] = api.typed_amount(credit_limit_raw)
                except APIError as e:  # a figure the books cannot keep as typed: the contact is refused
                    refused.append(t("import.record_refused", entity_id=name, refusal=api.error_message(e)))
                    continue
                except ValueError:
                    data["credit_limit"] = credit_limit_raw

            idem = f"csv:contact:{contact_import_identity(data)}"
            records.append({
                "entity_id": f"contact:{uuid.uuid4()}",
                "event_type": "crm.contact.created",
                "data": data,
                "source": "csv_import",
                "idempotency_key": idem,
            })

        try:
            result = await api.batch_import(token, "/crm/contacts/import/batch", records)
        except APIError as e:
            api.raise_if_signed_out(e)
            result = {"created": 0, "skipped": 0, "errors": [e.detail]}

        created = int(result.get("created", 0) or 0)
        skipped = int(result.get("skipped", 0) or 0)
        errors = [*refused, *(result.get("errors", []) or [])]

        await discard_import_csv(token, form, {**result, "errors": errors})
        return _csv_import_result_panel(
            created=created,
            skipped=skipped,
            errors=errors,
            entity_label=t("dashboard.contacts"),
            back_href="/contacts/customers",
            import_more_href="/crm/import/contacts",
            has_mapping=True,
        )

    # ── Backward compat: /crm/{contact_id:path} → /contacts/{contact_id} ──

    @app.post("/crm/contacts/bulk/delete")
    async def crm_bulk_delete_contacts(request: Request):
        """Proxy: browser JS -> UI server -> backend API."""
        from starlette.responses import JSONResponse
        token = _token(request)
        if not token:
            return JSONResponse({"detail": t("error.session_expired")}, status_code=401)
        try:
            body = await request.json()
            result = await api.bulk_delete_contacts(token, body.get("contact_ids", []))
            return JSONResponse(result)
        except APIError as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status)

    @app.post("/crm/contacts/merge")
    async def crm_merge_contacts(request: Request):
        """Proxy: browser JS -> UI server -> backend API."""
        from starlette.responses import JSONResponse
        token = _token(request)
        if not token:
            return JSONResponse({"detail": t("error.session_expired")}, status_code=401)
        try:
            body = await request.json()
            result = await api.merge_contacts(
                token,
                target_contact_id=body.get("target_contact_id", ""),
                source_contact_ids=body.get("source_contact_ids", []),
            )
            return JSONResponse(result)
        except APIError as e:
            return JSONResponse({"detail": e.detail}, status_code=e.status)

    @app.get("/crm/{contact_id}")
    async def crm_detail_redirect(contact_id: str):
        """Redirect old /crm/<id> URLs to /contacts/<id>. Only matches single path segments."""
        return RedirectResponse(f"/contacts/{contact_id}", status_code=302)
