# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Web Access > Payments: connect a Stripe account so customers can pay invoices online.

Five states, five jobs:
  no relay       - upsell Web Access (payments cannot work without it)
  no Stripe      - a sales page: one benefit-led pitch, one CTA, fee in the fine print
  connected      - an operating page: status, deposit-account selector, disconnect
  disconnecting  - a status line: new payments are stopped while existing ones finish
  revoked        - Stripe access was withdrawn while payments were in progress: one
                   action, reconnect the same account so they can be checked

Below any of the last four, the payments received for a company or invoice that no
longer exists, and the refunds of online payments that could not be applied yet, when
there are any. A payment's invoice cell is click-to-edit: choosing an invoice of the
current company records the payment there.
"""

from __future__ import annotations

from fasthtml.common import *
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

import ui.api_client as api
from ui.api_client import APIError, error_message
from ui.components.cloud_gate import upgrade_banner
from ui.components.module_off import module_off_page
from ui.components.shell import base_shell, page_header, page_title, flash, error_flash
from ui.components.table import (
    EMPTY, bank_account_labels, display_cell, editable_cell, fmt_money,
)
from ui.i18n import t
from ui.routes.settings import _check_permission, _token
from ui.routes.settings_cloud import (
    _cloud_tabs, _commercial_state, _has_team_features, _partner_tab_shown, _relay_has_paid_access,
)
from celerp.services.money import CURRENCY
from celerp.services.payments import ONLINE_DEPOSIT_ACCOUNT_KEY


def _pitch() -> FT:
    """Pre-connect sales page: one message, one action. The deposit selector and
    other admin controls stay out of sight until there is something to admin."""
    return Div(
        H3(t("pay.pitch_head"), style="margin-bottom:12px;"),
        Ul(
            Li(t("pay.pitch_li1")),
            Li(t("pay.pitch_li2")),
            Li(t("pay.pitch_li3")),
            style="margin:0 0 20px;line-height:1.9;",
        ),
        Form(Button(t("pay.connect_with_stripe"), type="submit", cls="btn btn--primary"),
             method="post", action="/settings/payments/connect"),
        # Button microcopy: "Free to set up." tight under the CTA, where it
        # reads as part of the button's promise. The fine print is capped at
        # 400px so its lines stay readable; the Stripe line sits apart, one
        # step smaller and lighter, as a trust footer rather than more copy.
        P(t("pay.pitch_free"), cls="form-hint", style="margin-top:8px;"),
        P(t("pay.pitch_fineprint"), cls="form-hint",
          style="margin-top:14px;max-width:400px;line-height:1.6;"),
        P(t("pay.pitch_stripe_cred"),
          style="margin-top:12px;max-width:400px;font-size:0.7rem;color:#9aa0b5;"),
        cls="settings-card",
    )


BOOKS_CELLS = {ONLINE_DEPOSIT_ACCOUNT_KEY: "pay.deposit_label", "stripe_payout_bank": "pay.payout_bank_label"}


def _books_url(key: str) -> str:
    return f"/settings/payments/books/{key}"


def _bank_labels(key: str, bank_accounts: list[dict]) -> dict[str, str]:
    """The choices of a books cell: the active bank accounts; a blank deposit account is
    the default deposit account, so it is the deposit cell's first choice."""
    labels = bank_account_labels([b for b in bank_accounts if b.get("is_active", True)])
    return {"": t("pay.deposit_default_option"), **labels} if key == ONLINE_DEPOSIT_ACCOUNT_KEY else labels


def _books_cell(key: str, value: str, bank_accounts: list[dict]) -> FT:
    """The bank account a books setting names, click to edit; a blank deposit account
    reads as the default deposit account, a blank payout bank as "--"."""
    labels = _bank_labels(key, bank_accounts)
    return display_cell(key, key, value or "", cell_type="select", label_map=labels,
                        edit_url=f"{_books_url(key)}/edit",
                        placeholder=labels.get("") if key == ONLINE_DEPOSIT_ACCOUNT_KEY else None)


def _books_editor(key: str, value: str, bank_accounts: list[dict]) -> FT:
    """The searchable list of bank accounts: Enter saves in place, Esc puts the cell back."""
    labels = _bank_labels(key, bank_accounts)
    return editable_cell(key, key, value or "", cell_type="select", options=list(labels), label_map=labels,
                         patch_url=_books_url(key), searchable=True, aria_label=t(BOOKS_CELLS[key]))


def _connected_panel(books: dict, bank_accounts: list[dict]) -> FT:
    """Post-connect operating page: status line, the accounts Stripe money books to, disconnect."""
    return Div(
        P(t("pay.settings_connected"), cls="form-hint"),
        P(t("pay.fee_note"), cls="form-hint"),
        Table(Tbody(*[Tr(Th(t(label)), _books_cell(key, books.get(key) or "", bank_accounts))
                      for key, label in BOOKS_CELLS.items()]), cls="data-table"),
        P(t("pay.deposit_hint"), cls="form-hint"),
        A(t("acct.add_bank_account"), href="/settings/accounting/bank-accounts/new", cls="btn btn--sm btn--outline"),
        Form(Button(t("btn.disconnect"), type="submit", cls="btn btn--danger"),
             method="post", action="/settings/payments/disconnect",
             data_confirm=t("pay.disconnect_confirm"),
             onsubmit="event.preventDefault();var form=this;celerpConfirm(form.dataset.confirm).then(function(yes){if(yes)form.submit();})",
             style="margin-top:24px;"),
    )


def _revoked() -> FT:
    """Access withdrawn at Stripe with payments still in progress: reconnecting the
    same account is the one way to finish checking them."""
    return Div(
        P(t("pay.settings_revoked"), cls="form-hint"),
        Form(Button(t("pay.reconnect_stripe"), type="submit", cls="btn btn--primary"),
             method="post", action="/settings/payments/connect"),
        cls="settings-card",
    )


def _unmatched(unmatched: dict) -> FT | str:
    """Payments received that could not be recorded on an invoice, then the refunds of
    online payments that could not be applied yet, each newest first."""
    return Div(_unmatched_payments(unmatched.get("items", [])),
               _unmatched_refunds(unmatched.get("refunds", [])))


def _where(row: dict) -> tuple:
    """The company and document cells of an unmatched row: their names, "--" marked deleted
    once they no longer exist here, or a note when the row never named an invoice."""
    def cell(name, named: bool = True) -> FT:
        if name:
            return Td(name)
        if not named:
            return Td(Span(t("pay.unmatched_no_invoice"), cls="text-muted"))
        return Td(EMPTY, " ", Span(t("pay.unmatched_deleted"), cls="text-muted"))
    return cell(row.get("company_name")), cell(row.get("document_ref"), row.get("document_id") is not None)


def _invoice_url(reference: str) -> str:
    return f"/settings/payments/unmatched/{quote(reference, safe='')}/invoice"


def _invoice_cell(reference: str, document_ref: str | None, named: bool = True) -> FT:
    """The invoice an unmatched payment was made for, "--" once it no longer exists, or
    a note when the payment never named one: click-to-edit, to record the payment on an
    invoice of the current company."""
    return display_cell(reference, "invoice", document_ref, cell_type="select",
                        edit_url=f"{_invoice_url(reference)}/edit",
                        placeholder=None if named else t("pay.unmatched_no_invoice"))


def _paid_on_url(reference: str) -> str:
    return f"/settings/payments/unmatched/{quote(reference, safe='')}/paid-on"


def _paid_on_cell(payment: dict) -> FT:
    """The day the payment was paid. Stripe's day is plain text; a payment Stripe never
    dated is click-to-edit, so a person enters the day before recording it, and a day a
    person entered is marked as theirs."""
    if payment.get("action") != "set_paid_date" and not payment.get("paid_on_set_by_person"):
        return Td(payment.get("paid_on") or EMPTY)
    cell = display_cell(payment["reference"], "paid_on", payment.get("paid_on"), cell_type="date",
                        edit_url=f"{_paid_on_url(payment['reference'])}/edit",
                        placeholder=t("pay.unmatched_paid_on_needed"))
    if not payment.get("paid_on_set_by_person"):
        return cell
    return cell(Span(" ", t("pay.unmatched_paid_on_by_person"), cls="text-muted"))


def _paid_on_editor(reference: str, value: str = "") -> FT:
    """The date input for the day the payment was paid: Enter saves it, Esc puts the cell back."""
    return editable_cell(reference, "paid_on", value, cell_type="date", patch_url=_paid_on_url(reference),
                         aria_label=t("pay.unmatched_paid_on"))


def _invoice_editor(reference: str, invoices: list[dict], value: str = "") -> FT:
    """The searchable list of the invoices the payment can be recorded on: Enter
    records it, Esc puts the cell back."""
    labels = {i["id"]: " - ".join(x for x in (i["ref"], i.get("contact_name"),
                                                fmt_money(i["outstanding"], i["currency"])) if x)
              for i in invoices}
    return editable_cell(reference, "invoice", value, cell_type="select", options=list(labels),
                         label_map=labels, patch_url=_invoice_url(reference), searchable=True,
                         aria_label=t("th.document"))


def _refusal(error: APIError) -> str:
    """Why the API refused, in the user's language, for the cell that asked. An ended
    session is raised again (raise_if_signed_out) so the browser goes to the sign-in page."""
    api.raise_if_signed_out(error)
    return error_message(error)


def _unmatched_payments(payments: list[dict]) -> FT | str:
    if not payments:
        return ""
    return Div(
        H3(t("pay.unmatched_head"), cls="section-title"),
        P(t("pay.unmatched_hint"), cls="form-hint"),
        Div(Table(
            Thead(Tr(Th(t("pay.unmatched_received")), Th(t("pay.unmatched_paid_on")), Th(t("label.reference")),
                     Th(t("label.amount"), cls="cell--number"), Th(t("th.company")), Th(t("th.document")))),
            Tbody(*[Tr(Td(p.get("received_on") or EMPTY), _paid_on_cell(p), Td(p["reference"]),
                       Td(fmt_money(p["amount"], p["currency"]), cls="cell--money"),
                       _where(p)[0], _invoice_cell(p["reference"], p.get("document_ref"), p.get("document_id") is not None))
                    for p in payments]),
            cls="data-table",
        ), cls="table-scroll-wrap"),
        cls="settings-card", style="margin-top:24px;",
    )


def _refund_url(refund: dict) -> str:
    return f"/settings/payments/unmatched-refunds/{quote(refund['refund_id'], safe='')}/{refund['cycle']}"


def _refund_key(refund: dict) -> str:
    return f"{refund['refund_id']}-{refund['cycle']}"


def _applied_cell(refund: dict) -> FT:
    """The invoice a person applied a refund to, "--" while it waits: click-to-edit, to
    apply it to an invoice of the current company holding its payment, with an undo
    once applied. A reversal follows its refund, so it has no cell of its own."""
    if refund["transition"] != "applied":
        return Td(EMPTY)
    cell = display_cell(_refund_key(refund), "applied", refund.get("applied_document_ref"), cell_type="select",
                        edit_url=f"{_refund_url(refund)}/invoice/edit")
    if not refund.get("applied_document_id"):
        return cell
    return cell(Button(t("pay.unmatched_refund_undo"), cls="btn btn--sm btn--outline",
                       hx_post=f"{_refund_url(refund)}/undo", hx_target="closest tr", hx_swap="outerHTML"))


def _refund_editor(refund: dict, invoices: list[dict], value: str = "") -> FT:
    """The searchable list of the invoices holding the refund's payment: Enter applies
    it, Esc puts the cell back. With none, it says why and what to do first."""
    labels = {i["id"]: " - ".join(x for x in (i["ref"], i.get("contact_name")) if x) for i in invoices}
    editor = editable_cell(_refund_key(refund), "applied", value, cell_type="select", options=list(labels),
                           label_map=labels, patch_url=f"{_refund_url(refund)}/invoice", searchable=True,
                           aria_label=t("pay.unmatched_refund_applied_to"))
    return editor if invoices else editor(P(t("pay.unmatched_refund_no_holder"), cls="form-hint"))


def _refund_row(r: dict, error: APIError | None = None) -> FT:
    applied = _applied_cell(r)
    return Tr(Td(r.get("received_on") or EMPTY), Td(r.get("refunded_on") or EMPTY), Td(r["reference"]),
              Td(fmt_money(r["amount"], r[CURRENCY]), cls="cell--money"),
              Td(t(f"pay.refund_{r['transition']}")), *_where(r),
              applied(P(_refusal(error), cls="cell-error")) if error else applied)


def _unmatched_refunds(refunds: list[dict]) -> FT | str:
    if not refunds:
        return ""
    return Div(
        H3(t("pay.unmatched_refunds_head"), cls="section-title"),
        P(t("pay.unmatched_refunds_hint"), cls="form-hint"),
        P(t("pay.unmatched_refunds_apply_hint"), cls="form-hint"),
        Div(Table(
            Thead(Tr(Th(t("pay.unmatched_received")), Th(t("pay.unmatched_refunded_on")), Th(t("label.reference")),
                     Th(t("label.amount"), cls="cell--number"), Th(t("th.type")), Th(t("th.company")),
                     Th(t("th.document")), Th(t("pay.unmatched_refund_applied_to")))),
            Tbody(*[_refund_row(r) for r in refunds]),
            cls="data-table",
        ), cls="table-scroll-wrap"),
        cls="settings-card", style="margin-top:24px;",
    )


def _page(relay_ok: bool, enabled: bool, books: dict,
          bank_accounts: list[dict], has_team_features: bool, can_claim: bool,
          state: str | None = None, unmatched: dict | None = None) -> FT:
    if not relay_ok:
        body = upgrade_banner(t("nav.payments"), t("pay.upgrade_desc"), plan="cloud")
    elif state == "revoked":
        body = _revoked()
    elif state == "disconnecting":
        body = Div(P(t("pay.settings_disconnecting"), cls="form-hint"), cls="settings-card")
    elif not enabled:
        body = _pitch()
    else:
        body = _connected_panel(books, bank_accounts)
    return Div(
        page_header(t("nav.payments")),
        _cloud_tabs("payments", has_team_features=has_team_features, can_claim=can_claim),
        body,
        _unmatched(unmatched or {}) if relay_ok else "",
    )


async def _load(token: str) -> tuple[bool, bool, dict, list[dict], str | None, dict]:
    relay_ok = False
    try:
        relay_ok = _relay_has_paid_access(await api.get_relay_status(token))
    except APIError:
        pass
    status = await api.get_payments_status(token)
    enabled = bool(status.get("enabled"))
    company = await api.get_company(token)
    books = {key: company.get(key) or "" for key in BOOKS_CELLS}
    banks: list[dict] = []
    if enabled:
        try:
            banks = (await api.get_bank_accounts(token)).get("items", [])
        except APIError:
            pass
    unmatched: dict = {}
    try:
        unmatched = await api.get_unmatched_payments(token)
    except APIError:
        pass  # only the installation owner sees them
    return relay_ok, enabled, books, banks, status.get("state"), unmatched


async def _documents_off(request: Request, token: str):
    """Online payments are recorded on invoices, so the page is Documents' to open:
    the shared module-off page while the company cannot use it, else None."""
    return await module_off_page(request, "celerp-docs", await api.get_company(token))


async def _page_with_error(request: Request, token: str, error: APIError):
    off = await _documents_off(request, token)
    if off is not None:
        return off
    relay_ok, enabled, books, banks, state, unmatched = await _load(token)
    has_team = _has_team_features(await _commercial_state(request))
    return await base_shell(
        Div(flash(str(error.detail)),
            _page(relay_ok, enabled, books, banks, has_team, await _partner_tab_shown(request, token), state=state,
                  unmatched=unmatched)),
        title=page_title("nav.payments"), nav_active="web-access", request=request)


async def _payment_row(token: str, reference: str) -> dict | None:
    """The unmatched payment *reference* as the list shows it, or None once it left."""
    return next((p for p in (await api.get_unmatched_payments(token)).get("items", [])
                 if p["reference"] == reference), None)


async def _refund_of(token: str, refund_id: str, cycle: int) -> dict | None:
    """The kept refund (*refund_id*, *cycle*) as the list shows it, or None once it left."""
    return next((r for r in (await api.get_unmatched_payments(token)).get("refunds", [])
                 if r["refund_id"] == refund_id and r["cycle"] == cycle and r["transition"] == "applied"), None)


async def _refused_cell(token: str, refund: dict, reason: str) -> FT:
    """The refund's cell as the list now shows it, with *reason* beside it: the editor
    cannot open because its invoices were refused, and no empty list stands in for them.
    The list read is not caught, so its own refusal reaches the app's handler."""
    found = await _refund_of(token, refund["refund_id"], refund["cycle"])
    return _applied_cell(found or refund)(P(reason, cls="cell-error"))


def setup_routes(app):
    @app.get("/settings/payments/unmatched-refunds/{refund_id}/{cycle}/invoice/edit")
    async def unmatched_refund_edit(request: Request, refund_id: str, cycle: int):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        refund = {"refund_id": refund_id, "cycle": cycle, "transition": "applied"}
        try:
            invoices = (await api.get_unmatched_refund_invoices(token, refund_id, cycle)).get("items", [])
        except APIError as e:
            return await _refused_cell(token, refund, _refusal(e))
        return _refund_editor(refund, invoices)

    @app.patch("/settings/payments/unmatched-refunds/{refund_id}/{cycle}/invoice")
    async def unmatched_refund_apply(request: Request, refund_id: str, cycle: int):
        """Apply the refund to the chosen invoice; the row shows where, with its undo.
        Refused, the editor stays open with the reason (GDR 2e)."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        refund = {"refund_id": refund_id, "cycle": cycle, "transition": "applied"}
        entity_id = str((await request.form()).get("value", "")).strip()
        if entity_id:
            try:
                await api.apply_unmatched_refund(token, refund_id, cycle, entity_id)
            except APIError as e:
                reason = _refusal(e)
                try:
                    invoices = (await api.get_unmatched_refund_invoices(token, refund_id, cycle)).get("items", [])
                except APIError as read:
                    api.raise_if_signed_out(read)
                    return await _refused_cell(token, refund, reason)
                return _refund_editor(refund, invoices, entity_id)(P(reason, cls="cell-error"))
            row = await _refund_of(token, refund_id, cycle)
            if row is not None:
                from ui.components.encode import html_response
                return html_response(_refund_row(row), headers={"HX-Retarget": "closest tr", "HX-Reswap": "outerHTML"})
            return Response("", headers={"HX-Retarget": "closest tr", "HX-Reswap": "delete"})
        return _applied_cell(await _refund_of(token, refund_id, cycle) or refund)

    @app.get("/settings/payments/unmatched-refunds/{refund_id}/{cycle}/invoice/display")
    async def unmatched_refund_display(request: Request, refund_id: str, cycle: int):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        refund = {"refund_id": refund_id, "cycle": cycle, "transition": "applied"}
        return _applied_cell(await _refund_of(token, refund_id, cycle) or refund)

    @app.post("/settings/payments/unmatched-refunds/{refund_id}/{cycle}/undo")
    async def unmatched_refund_undo(request: Request, refund_id: str, cycle: int):
        """Take the refund back from the invoice it was applied to; the row shows it
        waiting again. Refused, the row stays as it was with the reason."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        error = None
        try:
            await api.unapply_unmatched_refund(token, refund_id, cycle)
        except APIError as e:
            api.raise_if_signed_out(e)
            error = e
        row = await _refund_of(token, refund_id, cycle)
        if row is None:
            return Response("")
        return _refund_row(row, error)

    @app.get("/settings/payments/unmatched/{reference}/invoice/edit")
    async def unmatched_invoice_edit(request: Request, reference: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            invoices = (await api.get_unmatched_invoices(token, reference)).get("items", [])
        except APIError as e:
            row = await _payment_row(token, reference) if e.status == 409 else None
            return _invoice_cell(reference, (row or {}).get("document_ref"))(P(_refusal(e), cls="cell-error"))
        return _invoice_editor(reference, invoices)

    @app.patch("/settings/payments/unmatched/{reference}/invoice")
    async def unmatched_invoice_record(request: Request, reference: str):
        """Record the payment on the chosen invoice; the row leaves the list. Refused,
        the editor stays open with the reason and the row stays (GDR 2e)."""
        from starlette.responses import Response as _R
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        entity_id = str((await request.form()).get("value", "")).strip()
        if entity_id:
            try:
                await api.record_unmatched_payment(token, reference, entity_id)
            except APIError as e:
                try:
                    invoices = (await api.get_unmatched_invoices(token, reference)).get("items", [])
                except APIError:
                    invoices = []
                return _invoice_editor(reference, invoices, entity_id)(P(_refusal(e), cls="cell-error"))
            return _R("", headers={"HX-Retarget": "closest tr", "HX-Reswap": "delete"})
        row = await _payment_row(token, reference)
        return _invoice_cell(reference, (row or {}).get("document_ref"))

    @app.get("/settings/payments/unmatched/{reference}/paid-on/edit")
    async def unmatched_paid_on_edit(request: Request, reference: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        row = await _payment_row(token, reference)
        return _paid_on_editor(reference, (row or {}).get("paid_on") or "")

    @app.patch("/settings/payments/unmatched/{reference}/paid-on")
    async def unmatched_paid_on_set(request: Request, reference: str):
        """Save the day the payment was paid (an empty value clears a day a person
        entered). Refused, the editor stays open with the reason (GDR 2e)."""
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        value = str((await request.form()).get("value", "")).strip()
        try:
            await api.set_unmatched_paid_date(token, reference, value or None)
        except APIError as e:
            return _paid_on_editor(reference, value)(P(_refusal(e), cls="cell-error"))
        row = await _payment_row(token, reference)
        return _paid_on_cell(row) if row else Td(EMPTY)

    @app.get("/settings/payments/unmatched/{reference}/paid-on/display")
    async def unmatched_paid_on_display(request: Request, reference: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        row = await _payment_row(token, reference)
        return _paid_on_cell(row) if row else Td(EMPTY)

    @app.get("/settings/payments/unmatched/{reference}/invoice/display")
    async def unmatched_invoice_display(request: Request, reference: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            row = await _payment_row(token, reference)
        except APIError as e:
            return P(_refusal(e), cls="cell-error")
        return _invoice_cell(reference, (row or {}).get("document_ref"))


    @app.get("/settings/payments")
    async def payments_settings_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        redir = await _check_permission(request, "manage_integrations")
        if redir:
            return redir
        try:
            off = await _documents_off(request, token)
            if off is not None:
                return off
            relay_ok, enabled, books, banks, state, unmatched = await _load(token)
        except APIError as e:
            return await base_shell(error_flash(e), title=page_title("nav.payments"),
                                    nav_active="web-access", request=request)
        has_team = _has_team_features(await _commercial_state(request))
        return await base_shell(
            _page(relay_ok, enabled, books, banks, has_team, await _partner_tab_shown(request, token),
                  state=state,
                  unmatched=unmatched),
            title=page_title("nav.payments"), nav_active="web-access", request=request)

    async def _books_banks(token: str) -> list[dict]:
        return (await api.get_bank_accounts(token)).get("items", [])

    @app.get("/settings/payments/books/{key}/edit")
    async def payments_books_edit(request: Request, key: str):
        if key not in BOOKS_CELLS:
            return Response(status_code=404)
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            company, banks = await api.get_company(token), await _books_banks(token)
        except APIError as e:
            return P(_refusal(e), cls="cell-error")
        return _books_editor(key, company.get(key) or "", banks)

    @app.get("/settings/payments/books/{key}/display")
    async def payments_books_display(request: Request, key: str):
        if key not in BOOKS_CELLS:
            return Response(status_code=404)
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            company, banks = await api.get_company(token), await _books_banks(token)
        except APIError as e:
            return P(_refusal(e), cls="cell-error")
        return _books_cell(key, company.get(key) or "", banks)

    @app.patch("/settings/payments/books/{key}")
    async def payments_books_save(request: Request, key: str):
        """Save the chosen bank account in place. Refused (not an active bank account, or
        no permission to change the books), the editor stays open with the reason and the
        old value stays in place."""
        if key not in BOOKS_CELLS:
            return Response(status_code=404)
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        value = str((await request.form()).get("value", "")).strip()
        try:
            banks = await _books_banks(token)
        except APIError as e:
            return P(_refusal(e), cls="cell-error")
        try:
            await api.patch_company(token, {key: value})
        except APIError as e:
            return _books_editor(key, value, banks)(P(_refusal(e), cls="cell-error"))
        return _books_cell(key, value, banks)

    @app.post("/settings/payments/connect")
    async def payments_connect(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        redir = await _check_permission(request, "manage_integrations")
        if redir:
            return redir
        try:
            result = await api.start_payments_connect(token)
        except APIError as e:
            return await _page_with_error(request, token, e)
        return RedirectResponse(result.get("url", "/settings/payments"), status_code=302)

    @app.post("/settings/payments/disconnect")
    async def payments_disconnect(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        redir = await _check_permission(request, "manage_integrations")
        if redir:
            return redir
        try:
            await api.disconnect_payments(token)
        except APIError as e:
            return await _page_with_error(request, token, e)
        return RedirectResponse("/settings/payments", status_code=302)
