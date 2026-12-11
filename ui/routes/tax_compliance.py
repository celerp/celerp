# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Settings > Tax compliance: the company's tax authority obligation with its branches and
permits, each value click-to-edit, with the checklist of what issuing under it still needs; and Credentials: the certificates and keys the compliance
module uses with its tax authority, listed by label and fingerprint only, with Add, Replace and
Delete; and Approval: the compliance module version the tax authority approved, newest record
first, with the classification, submissions and authorization that let a newer version run. Every
row and refusal comes from the API (celerp/routers/tax_compliance.py)."""
from __future__ import annotations

from urllib.parse import urlencode

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

import ui.api_client as api
from ui.api_client import APIError
from ui.components.encode import safe_url
from ui.components.list_page import filter_field, filter_panel, list_page_header, select_field
from ui.components.shell import base_shell, no_access_banner, page_title
from ui.components.table import (
    EMPTY, breadcrumbs, display_cell, display_enum, editable_cell, empty_state_cta, format_value,
    searchable_select,
)
from celerp.compliance import APPROVAL_PATH, CREDENTIALS_PATH, OPERATIONS_PATH, SETTINGS_PATH
from celerp.compliance.answers import SUBMITTED
from celerp.compliance.operations import STATES
from ui.config import get_token as _token
from ui.i18n import t

_APPROVAL = "approval-section"
_SECTION = "credentials-section"
_OBLIGATION = "obligation-section"
# Click-to-edit values: the obligation's, and each branch's (its permit's but the point of sale).
_OBLIGATION_FIELDS = {"module": "th.module", "from": "th.valid_from", "to": "th.valid_to"}
_BRANCH_FIELDS = {"pos": "compliance.th_pos", "reference": "compliance.th_permit",
                  "scope": "compliance.th_permit_scope", "from": "th.valid_from", "to": "th.valid_to"}
_DAYS = ("from", "to")
# The values a classification and a submission state take (celerp.compliance.records).
_CLASSIFICATIONS = ("non_material", "reapproved")
_STATES = ("required", "filed", "approved", "not_required")


def _error(e: APIError) -> FT:
    api.raise_if_signed_out(e)
    return no_access_banner(e) if e.status == 403 else Div(api.error_message(e), cls="error-banner")


def _secret_fields(required_label: bool) -> list:
    """The label, and the credential as an uploaded file or pasted text."""
    return [
        Label(t("th.label"), Input(type="text", name="label", maxlength="100", required=required_label,
                                   cls="form-input")),
        Label(t("compliance.credential_file"), Input(type="file", name="file", cls="form-input")),
        Label(t("compliance.credential_paste"), Textarea("", name="secret", rows="3", cls="form-input")),
    ]


def _form(action: str, *fields, submit: str) -> FT:
    return Form(*fields, Button(submit, type="submit", cls="btn btn--primary"),
                hx_post=safe_url(action), hx_encoding="multipart/form-data", hx_target=f"#{_SECTION}",
                hx_swap="outerHTML", cls="form-stack")


def _add_form(modules: list[str]) -> FT:
    module = Label(t("th.module"), Select(*[Option(m, value=m) for m in modules], name="module", cls="form-input"))
    return Details(Summary(t("compliance.credential_add"), cls="btn btn--secondary"),
                   _form(CREDENTIALS_PATH, *_secret_fields(True), module, submit=t("btn.save")), id="credential-add")


def _row(row: dict) -> FT:
    handle = row["handle"]
    replace = Details(Summary(t("compliance.credential_replace"), cls="btn btn--ghost"),
                      _form(f"{CREDENTIALS_PATH}/{handle}/replace", *_secret_fields(False),
                            submit=t("compliance.credential_replace")))
    delete = Button(t("btn.delete"), cls="btn btn--ghost", hx_post=safe_url(f"{CREDENTIALS_PATH}/{handle}/delete"),
                    hx_target=f"#{_SECTION}", hx_swap="outerHTML",
                    hx_confirm=t("compliance.credential_delete_confirm", label=row["label"]))
    return Tr(Td(row["label"]), Td(Code(row["fingerprint"])), Td(row["module"]),
              Td(format_value(row["created_at"], "date")), Td(row.get("status") or t("compliance.credential_ready")),
              Td(replace, delete), cls="data-row", id=f"credential-{handle}")


def _section(rows: list[dict]) -> FT:
    modules = sorted({r["module"] for r in rows})
    if not rows:
        body = empty_state_cta(t("compliance.credentials_empty"), hint=t("compliance.credentials_summary"),
                               more=(_add_form(modules),))
    else:
        head = Tr(*[Th(t(k)) for k in ("th.label", "compliance.th_fingerprint", "th.module", "th.date", "th.status")],
                  Th(EMPTY))
        body = Div(_add_form(modules), Div(Table(Thead(head), Tbody(*[_row(r) for r in rows]), cls="data-table"),
                                           cls="table-scroll-wrap"))
    return Div(body, id=_SECTION)


def _record_form(kind: str, summary: str, *fields, primary: bool = False) -> FT:
    """A Details form posting one ``kind`` record; the trail re-renders in place."""
    return Details(Summary(summary, cls="btn btn--primary" if primary else "btn btn--secondary"), Form(
        Input(type="hidden", name="kind", value=kind), *fields,
        Button(t("btn.save"), type="submit", cls="btn btn--primary"),
        hx_post=safe_url(APPROVAL_PATH), hx_target=f"#{_APPROVAL}", hx_swap="outerHTML", cls="form-stack"),
        id=f"record-{kind}")


def _reference(required: bool) -> FT:
    return Label(t("compliance.th_reference"), Input(type="text", name="reference", maxlength="100",
                                                     required=required, cls="form-input"))


def _record_forms(state: dict) -> list:
    """Classification, submission and authorization of the approved or the waiting version."""
    versions = [v for v in (state.get("candidate"), state.get("approved")) if v]
    if not versions:
        return []
    # A record of the version waiting names the package this page read.
    version = Div(Label(t("th.version"), searchable_select("module_version", versions, value=versions[0])),
                  Input(type="hidden", name="module_digest", value=state.get("candidate_digest") or ""))
    forms = [_record_form("classification", t("compliance.classify"), version, Label(
        t("compliance.th_classification"),
        searchable_select("classification", [(c, t(f"compliance.classification_{c}")) for c in _CLASSIFICATIONS])),
        _reference(False))]
    if state.get("submission_kinds"):
        forms.append(_record_form("submission", t("compliance.submission_record"), version, Label(
            t("compliance.th_submission"),
            searchable_select("key", [(k["key"], k["label"]) for k in state["submission_kinds"]])),
            Label(t("th.status"), searchable_select("state", [(x, t(f"compliance.state_{x}")) for x in _STATES]))))
    forms.append(_record_form("authorization", t("compliance.authorize"), version, _reference(True)))
    return forms


def _record_details(row: dict) -> str:
    body = row["body"]
    if row["kind"] == "classification":
        return t(f"compliance.classification_{body['classification']}")
    if row["kind"] == "submission":
        return f"{body['key']}: {t('compliance.state_' + body['state'])}"
    return EMPTY


def _approval_section(rows: list[dict], state: dict) -> FT:
    """The approval trail newest first, with Register approved baseline and the record forms;
    the module's failure to list its submissions is said, not hidden."""
    register = _record_form("approval", t("compliance.approval_register"), _reference(True), primary=True)
    notice = (P(t("compliance.err_submissions_unreadable", module=state["module"]), cls="error-banner")
              if state.get("submissions_unreadable") else "")
    if not rows:
        return Div(notice, empty_state_cta(t("compliance.approval_empty"), hint=t("compliance.approval_summary"),
                                           more=(register,)), id=_APPROVAL)
    head = Tr(*[Th(t(k)) for k in ("th.date", "compliance.th_record", "th.version", "th.details",
                                   "compliance.th_reference")])
    body = [Tr(Td(format_value(r["created_at"], "date")), Td(t(f"compliance.kind_{r['kind']}")),
               Td(r["module_version"] or EMPTY), Td(_record_details(r)), Td(r.get("reference") or EMPTY),
               cls="data-row") for r in rows]
    return Div(notice, Div(register, *_record_forms(state), cls="toolbar"),
               Div(Table(Thead(head), Tbody(*body), cls="data-table"), cls="table-scroll-wrap"), id=_APPROVAL)


def _cell_url(branch_id: str | None, field: str) -> str:
    return safe_url(f"{SETTINGS_PATH}/branches/{branch_id}/{field}" if branch_id else f"{SETTINGS_PATH}/obligation/{field}")


def _branch_value(branch: dict, field: str):
    return branch["pos"] if field == "pos" else branch["permit"].get(field)


def _cell(branch_id: str | None, field: str, value) -> FT:
    return display_cell(branch_id or "obligation", field, value or None, cell_type="date" if field in _DAYS else "text",
                        edit_url=_cell_url(branch_id, field) + "/edit")


def _editor(branch_id: str | None, field: str, value, modules: list[str] = ()) -> FT:
    url = _cell_url(branch_id, field)
    label = t((_BRANCH_FIELDS if branch_id else _OBLIGATION_FIELDS)[field])
    if field == "module":
        return editable_cell("obligation", field, value, cell_type="select", options=list(modules),
                             patch_url=url, searchable=True, aria_label=label)
    return editable_cell(branch_id or "obligation", field, value or "", cell_type="date" if field in _DAYS else "text",
                         patch_url=url, aria_label=label)


def _missing():
    return Response(status_code=404)


def _date_input(name: str, required: bool) -> FT:
    return Input(type="date", name=name, required=required, cls="form-input")


def _obligation_form(modules: list[str]) -> FT:
    return Details(Summary(t("compliance.obligation_add"), cls="btn btn--primary"), Form(
        Label(t("th.module"), searchable_select("module", modules)),
        Label(t("th.valid_from"), _date_input("from", True)), Label(t("th.valid_to"), _date_input("to", False)),
        Button(t("btn.save"), type="submit", cls="btn btn--primary"),
        hx_post=safe_url(SETTINGS_PATH + "/obligation"), hx_target=f"#{_OBLIGATION}", hx_swap="outerHTML",
        cls="form-stack"), id="obligation-add")


def _branch_form(locations: list[dict]) -> FT:
    return Details(Summary(t("compliance.branch_add"), cls="btn btn--secondary"), Form(
        Label(t("th.location"), searchable_select("location_id", [(str(x["id"]), x["name"]) for x in locations])),
        Label(t("compliance.th_pos"), Input(type="text", name="pos", maxlength="64", cls="form-input")),
        Label(t("compliance.th_permit"), Input(type="text", name="reference", maxlength="100", required=True,
                                               cls="form-input")),
        Label(t("compliance.th_permit_scope"), Input(type="text", name="scope", maxlength="200", cls="form-input")),
        Label(t("th.valid_from"), _date_input("from", True)), Label(t("th.valid_to"), _date_input("to", False)),
        Button(t("btn.save"), type="submit", cls="btn btn--primary"),
        hx_post=safe_url(SETTINGS_PATH + "/branches"), hx_target=f"#{_OBLIGATION}", hx_swap="outerHTML",
        cls="form-stack"), id="branch-add")


def _checklist_panel(checklist: dict) -> FT:
    """What issuing under the obligation still needs, in the order it is set up (a list of
    steps, not newest first), each open item linking to the page that resolves it; then the
    module's rule changes still to come, soonest first, and the authority ranges running out."""
    rows = [Tr(Td(t(f"compliance.item_{i['key']}")),
               Td(Span(t("compliance.checklist_ready"), cls="badge badge--active") if i["ready"]
                  else Span(t("compliance.checklist_open"), cls="badge badge--danger")),
               Td(A(i["message"], href=safe_url(i["link"]), cls="auth-link") if not i["ready"] else EMPTY),
               cls="data-row") for i in checklist["items"]]
    parts = [H3(t("compliance.checklist_heading")),
             P(t("compliance.checklist_all_ready") if checklist["ready"] else t("compliance.checklist_open_items"),
               cls="form-hint"),
             Div(Table(Thead(Tr(Th(t("th.item")), Th(t("th.status")), Th(t("th.description")))), Tbody(*rows),
                       cls="data-table"), cls="table-scroll-wrap")]
    if checklist["rule_changes"]:
        parts += [H3(t("compliance.rule_changes_heading")), Div(Table(
            Thead(Tr(Th(t("compliance.th_effective")), Th(t("th.version")), Th(t("th.description")))),
            Tbody(*[Tr(Td(format_value(c["effective"], "date")), Td(c["version"]), Td(c.get("summary") or EMPTY),
                       cls="data-row") for c in checklist["rule_changes"]]), cls="data-table"), cls="table-scroll-wrap")]
    if checklist["ranges"]:
        parts += [H3(t("compliance.ranges_heading")), Div(Table(
            Thead(Tr(Th(t("compliance.th_series")), Th(t("compliance.th_reference")), Th(t("th.valid_to")),
                     Th(t("compliance.th_numbers_left"), cls="cell--number"))),
            Tbody(*[Tr(Td(r["series"]), Td(r["reference"]), Td(format_value(r["expires"], "date")),
                       Td(str(r["left"]), cls="cell--number"), cls="data-row") for r in checklist["ranges"]]),
            cls="data-table"), cls="table-scroll-wrap")]
    return Div(*parts, id="compliance-checklist")


def _obligation_section(read: dict, locations: list[dict], checklist: dict) -> FT:
    value = read["tax_compliance"]
    ob = value.get("obligation")
    if ob is None:
        return Div(empty_state_cta(t("compliance.no_obligation"), more=(_obligation_form(read["modules"]),)),
                   id=_OBLIGATION)
    names = {str(x["id"]): x["name"] for x in locations}
    head = Tr(Th(t("label.country")), *[Th(t(k)) for k in _OBLIGATION_FIELDS.values()])
    obligation = Table(Thead(head), Tbody(Tr(Td(ob["country"]), *[_cell(None, f, ob[f]) for f in _OBLIGATION_FIELDS],
                                             cls="data-row")), cls="data-table")
    rows = value.get("branches") or []
    branch_head = Tr(Th(t("th.location")), *[Th(t(k)) for k in _BRANCH_FIELDS.values()])
    branches = Table(Thead(branch_head), Tbody(*[
        Tr(Td(names.get(b["location_id"], EMPTY)), *[_cell(b["branch_id"], f, _branch_value(b, f)) for f in _BRANCH_FIELDS],
           cls="data-row", id=f"branch-{b['branch_id']}") for b in rows]), cls="data-table") if rows \
        else P(t("compliance.branches_empty"), cls="text-muted")
    return Div(Div(obligation, cls="table-scroll-wrap"), _checklist_panel(checklist),
               H3(t("compliance.branches_heading")), _branch_form(locations),
               Div(branches, cls="table-scroll-wrap"), id=_OBLIGATION)


_OPERATIONS = "operations-list"
# The event a recorded outcome sends so the operations list reloads with its own filters.
OUTCOME_RECORDED = "compliance-outcome-recorded"
OPERATION_FILTERS = ("state", "from", "to")


def _operation_filters(params: dict) -> FT:
    any_ = [("", t("activity.filter_any"))]
    dates = [filter_field(t(label), Input(type="date", name=name, value=params.get(name) or "",
                                          cls="form-input form-input--sm", onchange="this.form.submit()"),
                          field_id=f"operations-{name}") for name, label in (("from", "filter.from"), ("to", "filter.to"))]
    return filter_panel(OPERATIONS_PATH, select_field(
        "state", t("th.status"), any_ + [(s, display_enum(s, "statutory_operation")) for s in STATES],
        params.get("state") or ""), *dates, reset_href=OPERATIONS_PATH)


def _outcome_form(op: dict) -> FT:
    """Record the authority's answer for an operation whose answer never came (admin)."""
    states = [(s, display_enum(s, "statutory_operation")) for s in SUBMITTED]
    return Details(Summary(t("compliance.outcome_record"), cls="btn btn--secondary btn--sm"), Form(
        Label(t("th.status"), Select(*[Option(text, value=key) for key, text in states], name="state",
                                     cls="form-input")),
        Label(t("compliance.th_reference"), Input(type="text", name="reference", required=True, maxlength="100",
                                                  cls="form-input")),
        Button(t("compliance.outcome_record"), type="submit", cls="btn btn--primary btn--sm"),
        hx_post=safe_url(f"{OPERATIONS_PATH}/{op['operation_id']}/outcome"), hx_swap="none", cls="form-stack"))


def _operations_section(rows: list[dict], breaks: list[dict], params: dict) -> FT:
    """The operations newest first with their chain check; an operation with no answer
    offers Record authority outcome. The section reloads itself, filters kept, once one is recorded."""
    query = urlencode({k: v for k, v in params.items() if v})
    reload = {"hx_get": safe_url(f"{OPERATIONS_PATH}?{query}" if query else OPERATIONS_PATH),
              "hx_trigger": f"{OUTCOME_RECORDED} from:body", "hx_select": f"#{_OPERATIONS}", "hx_swap": "outerHTML"}
    chain = (P(t("compliance.chain_broken", records=", ".join(f"{b['series']} #{b['seq']}" for b in breaks)),
               cls="error-banner") if breaks else P(t("compliance.chain_intact"), cls="muted"))
    if not rows:
        return Div(_operation_filters(params), chain, empty_state_cta(t("compliance.operations_empty"),
                                                                      hint=t("compliance.operations_summary")),
                   id=_OPERATIONS, **reload)
    head = Tr(*[Th(t(k)) for k in ("th.date", "th.document", "compliance.th_operation", "th.status",
                                   "compliance.th_answer", "")])
    body = [Tr(Td(format_value(r["opened_at"], "date")),
               Td(A(r["number"], href=safe_url(f"/docs/{r['document_id']}")) if r["kind"] != "return" else r["number"]),
               Td(display_enum(r["kind"], "statutory_kind")), Td(display_enum(r["state"], "statutory_operation")),
               Td(r.get("message") or ", ".join((r.get("authority_ref") or {}).values())
                  or (t("compliance.waiting_module_off") if r.get("waiting") == "module_off" else EMPTY)),
               Td(_outcome_form(r) if r["state"] == "outcome_unknown" else ""), cls="data-row") for r in rows]
    return Div(_operation_filters(params), chain,
               Div(Table(Thead(head), Tbody(*body), cls="data-table"), cls="table-scroll-wrap"), id=_OPERATIONS,
               **reload)


async def _obligation_read(token: str) -> FT:
    return _obligation_section(await api.compliance_obligation(token), await _locations(token),
                               await api.compliance_checklist(token))


async def _locations(token: str) -> list[dict]:
    rows = await api.get_locations(token)
    return rows.get("items", rows) if isinstance(rows, dict) else rows


async def _upload(request: Request) -> tuple[dict, tuple[str, bytes, str] | None]:
    form = await request.form()
    upload = form.get("file")
    file = (upload.filename, await upload.read(), upload.content_type or "application/octet-stream") \
        if getattr(upload, "filename", "") else None
    return {k: form.get(k) or "" for k in ("label", "module", "secret") if form.get(k) is not None}, file


def setup_routes(app):

    @app.get(SETTINGS_PATH)
    async def tax_compliance_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            content = await _obligation_read(token)
        except APIError as e:
            content = _error(e)
        crumbs = breadcrumbs([(t("page.settings"), "/settings"), (t("page.tax_compliance"), None)])
        return await base_shell(crumbs, list_page_header(t("page.tax_compliance"), summary=t("compliance.settings_summary")),
                                content, title=page_title("page.tax_compliance"), nav_active="settings",
                                request=request)

    async def _obligation_after(request: Request, change) -> FT:
        """The obligation section after ``change``, or the refusal as the page's error text."""
        token = _token(request)
        try:
            await change(token)
            return await _obligation_read(token)
        except APIError as e:
            return api.refusal_response(e)

    def _dates(form) -> dict:
        return {"from": form.get("from") or None, "to": form.get("to") or None}

    @app.post(SETTINGS_PATH + "/obligation")
    async def tax_compliance_obligation_add(request: Request):
        form = await request.form()

        async def change(token):
            read = await api.compliance_obligation(token)
            value = {"obligation": {"country": (await api.get_company(token)).get("settings", {}).get("country"),
                                    "module": form.get("module") or "", **_dates(form)},
                     "branches": read["tax_compliance"].get("branches") or []}
            await api.compliance_obligation_save(token, value, read["digest"])
        return await _obligation_after(request, change)

    @app.post(SETTINGS_PATH + "/branches")
    async def tax_compliance_branch_add(request: Request):
        form = await request.form()
        body = {"location_id": form.get("location_id") or "", "pos": form.get("pos") or "",
                "permit": {"reference": form.get("reference") or "", "scope": form.get("scope") or "", **_dates(form)}}
        return await _obligation_after(request, lambda token: api.compliance_branch_add(token, body))

    async def _current(token: str, branch_id: str | None, field: str):
        """The value shown in the cell, and the read it came from."""
        read = await api.compliance_obligation(token)
        value = read["tax_compliance"]
        if branch_id is None:
            return (value.get("obligation") or {}).get(field), read
        branch = next((b for b in value.get("branches") or [] if b["branch_id"] == branch_id), None)
        return (_branch_value(branch, field) if branch else None), read

    async def _cell_view(request: Request, branch_id: str | None, field: str, edit: bool):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            value, read = await _current(token, branch_id, field)
        except APIError as e:
            api.raise_if_signed_out(e)
            return P(api.error_message(e), cls="cell-error")
        return _editor(branch_id, field, value, read["modules"]) if edit else _cell(branch_id, field, value)

    async def _cell_save(request: Request, branch_id: str | None, field: str):
        token = _token(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        typed = str((await request.form()).get("value", "")).strip()
        modules: list[str] = []
        try:
            value, read = await _current(token, branch_id, field)
            modules, stored = read["modules"], read["tax_compliance"]
            if branch_id is None:
                ob = {**(stored.get("obligation") or {}), field: typed or None}
                await api.compliance_obligation_save(token, {**stored, "obligation": ob}, read["digest"])
            else:
                body = {"pos": typed} if field == "pos" else {"permit": {field: typed or None}}
                await api.compliance_branch_update(token, branch_id, body)
        except APIError as e:
            api.raise_if_signed_out(e)
            return _editor(branch_id, field, typed, modules)(P(api.error_message(e), cls="cell-error"))
        return _cell(branch_id, field, typed or None)

    @app.get(SETTINGS_PATH + "/obligation/{field}/edit")
    async def tax_compliance_obligation_edit(request: Request, field: str):
        return await _cell_view(request, None, field, True) if field in _OBLIGATION_FIELDS else _missing()

    @app.get(SETTINGS_PATH + "/obligation/{field}/display")
    async def tax_compliance_obligation_display(request: Request, field: str):
        return await _cell_view(request, None, field, False) if field in _OBLIGATION_FIELDS else _missing()

    @app.patch(SETTINGS_PATH + "/obligation/{field}")
    async def tax_compliance_obligation_save(request: Request, field: str):
        return await _cell_save(request, None, field) if field in _OBLIGATION_FIELDS else _missing()

    @app.get(SETTINGS_PATH + "/branches/{branch_id}/{field}/edit")
    async def tax_compliance_branch_edit(request: Request, branch_id: str, field: str):
        return await _cell_view(request, branch_id, field, True) if field in _BRANCH_FIELDS else _missing()

    @app.get(SETTINGS_PATH + "/branches/{branch_id}/{field}/display")
    async def tax_compliance_branch_display(request: Request, branch_id: str, field: str):
        return await _cell_view(request, branch_id, field, False) if field in _BRANCH_FIELDS else _missing()

    @app.patch(SETTINGS_PATH + "/branches/{branch_id}/{field}")
    async def tax_compliance_branch_save(request: Request, branch_id: str, field: str):
        return await _cell_save(request, branch_id, field) if field in _BRANCH_FIELDS else _missing()

    @app.get(CREDENTIALS_PATH)
    async def compliance_credentials_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            content = _section(await api.compliance_credentials(token))
        except APIError as e:
            content = _error(e)
        crumbs = breadcrumbs([(t("page.settings"), "/settings"), (t("page.tax_compliance"), SETTINGS_PATH),
                              (t("page.tax_compliance_credentials"), None)])
        return await base_shell(crumbs, list_page_header(t("page.tax_compliance_credentials"),
                                                         summary=t("compliance.credentials_summary")),
                                content, title=page_title("page.tax_compliance_credentials"),
                                nav_active="settings", request=request)

    async def _after(request: Request, change) -> FT:
        """The credentials section after ``change``, or the refusal as the page's error text."""
        token = _token(request)
        try:
            await change(token)
            return _section(await api.compliance_credentials(token))
        except APIError as e:
            return api.refusal_response(e)

    @app.post(CREDENTIALS_PATH)
    async def compliance_credential_add(request: Request):
        form, file = await _upload(request)
        return await _after(request, lambda token: api.compliance_credential_add(token, form, file))

    @app.post(CREDENTIALS_PATH + "/{handle}/replace")
    async def compliance_credential_replace(request: Request, handle: str):
        form, file = await _upload(request)
        return await _after(request, lambda token: api.compliance_credential_replace(token, handle, form, file))

    @app.post(CREDENTIALS_PATH + "/{handle}/delete")
    async def compliance_credential_delete(request: Request, handle: str):
        return await _after(request, lambda token: api.compliance_credential_delete(token, handle))

    async def _approval_content(token: str) -> FT:
        return _approval_section(await api.compliance_records(token), await api.compliance_approval(token))

    @app.get(APPROVAL_PATH)
    async def compliance_approval_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        try:
            content = await _approval_content(token)
        except APIError as e:
            content = _error(e)
        crumbs = breadcrumbs([(t("page.settings"), "/settings"), (t("page.tax_compliance"), SETTINGS_PATH),
                              (t("page.tax_compliance_approval"), None)])
        return await base_shell(crumbs, list_page_header(t("page.tax_compliance_approval"),
                                                         summary=t("compliance.approval_summary")),
                                content, title=page_title("page.tax_compliance_approval"),
                                nav_active="settings", request=request)

    @app.post(APPROVAL_PATH)
    async def compliance_record_add(request: Request):
        form = await request.form()
        token = _token(request)
        kind = form.get("kind") or ""
        body = {"kind": kind, "reference": form.get("reference") or None}
        if kind != "approval":
            body["module_version"] = form.get("module_version") or ""
            body["module_digest"] = form.get("module_digest") or None
            body["body"] = ({"classification": form.get("classification") or ""} if kind == "classification" else
                            {"key": form.get("key") or "", "state": form.get("state") or ""}
                            if kind == "submission" else {})
        try:
            await api.compliance_record_add(token, body)
            return await _approval_content(token)
        except APIError as e:
            return api.refusal_response(e)

    @app.get(OPERATIONS_PATH)
    async def compliance_operations_page(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        params = {k: request.query_params.get(k) or "" for k in OPERATION_FILTERS}
        try:
            content = _operations_section(await api.compliance_operations(token, params),
                                          await api.compliance_chain(token), params)
        except APIError as e:
            content = _error(e)
        crumbs = breadcrumbs([(t("page.settings"), "/settings"), (t("page.tax_compliance"), SETTINGS_PATH),
                              (t("page.tax_compliance_operations"), None)])
        return await base_shell(crumbs, list_page_header(t("page.tax_compliance_operations"),
                                                         summary=t("compliance.operations_summary")),
                                content, title=page_title("page.tax_compliance_operations"),
                                nav_active="settings", request=request)

    @app.post(OPERATIONS_PATH + "/{operation_id}/outcome")
    async def compliance_outcome_record(request: Request, operation_id: str):
        form = await request.form()
        token = _token(request)
        try:
            await api.compliance_outcome(token, operation_id, {"state": form.get("state") or "",
                                                               "reference": form.get("reference") or ""})
        except APIError as e:
            return api.refusal_response(e)
        return Response(status_code=204, headers={"HX-Trigger": OUTCOME_RECORDED})
