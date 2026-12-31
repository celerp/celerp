# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Reports > Tax returns: the return types and periods the company's compliance module
defines, and one return's boxes, lines to classify or exclude, missing withholding
certificates and the tie to the tax accounts, with Prepare, Export, Mark filed and Amend, and
for a restored company's past period the record of a submission made elsewhere.
Every figure and refusal comes from the API (celerp/routers/tax_returns.py)."""
from __future__ import annotations

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse, Response

import ui.api_client as api
from celerp.compliance import OPERATIONS_PATH, RETURN_ROUTE, RETURNS_PATH as LIST
from celerp.compliance.answers import SUBMITTED
from celerp.compliance.operations import OPEN_STATES
from celerp.compliance.returns import BOX_AMOUNTS, BOX_FIELDS, RECORD_FIELDS, RECORD_REFUSED
from ui.api_client import APIError
from ui.components.encode import inert_media_type, safe_url
from ui.components.operation_key import FIELD, operation_key_input, required_operation_key
from ui.components.list_page import filter_field, filter_panel, list_page_header, select_field
from ui.components.report_kit import href
from ui.components.shell import base_shell, no_access_banner, page_header, page_title
from ui.components.table import (EMPTY, NUM, breadcrumbs, bulk_toolbar, display_enum, format_value,
                                 searchable_select, select_all_th)
from ui.config import get_token as _token
from ui.i18n import get_lang, refusal_text, t

_ROUTE = LIST + RETURN_ROUTE
_STATUSES = ("prepared", "filed", "amended")
_LINE_ACTIONS = ("classify", "exclude", "unmark")
# A record refused because the return moved after the page was shown (its history: another
# submission, a restore, the taxpayer; or the figures confirmed), or because what it states is
# about a submission the return already holds (which one, or whether it is another, is the
# person's to say). It comes back as the return now with the form kept (``_answer``).
_REFRESHED = ("tax_return.err_record_stale", "tax_return.err_stale")
_IDENTIFY = ("tax_return.err_record_existing", "tax_return.err_record_ambiguous",
             "tax_return.err_record_contradicts", "tax_return.err_record_lineage")
# The refusals that name held submissions to choose from (``_record_form``'s choice).
_CHOOSE = ("tax_return.err_record_ambiguous", "tax_return.err_record_contradicts")


def _return_path(rtype: str, period: str, action: str = "") -> str:
    return f"{LIST}/{rtype}/{period}" + (f"/{action}" if action else "")


async def _page(request: Request, *content, title: str) -> FT:
    return await base_shell(*content, title=title, nav_active="reports", request=request)


def _error(e: APIError) -> FT:
    api.raise_if_signed_out(e)
    return no_access_banner(e) if e.status == 403 else Div(api.error_message(e), cls="error-banner")


def _table(head: list, rows: list, numeric: set[int] = frozenset()) -> FT:
    """A plain data table; the columns whose index is in ``numeric`` hold amounts (right aligned)."""
    def _cells(tag, values):
        return [tag(v, cls="cell--number") if n in numeric else tag(v) for n, v in enumerate(values)]
    return Div(Table(Thead(Tr(*_cells(Th, head))), Tbody(*[Tr(*_cells(Td, r), cls="data-row") for r in rows]),
                     cls="data-table"), cls="table-scroll-wrap")


def _status(status: str | None) -> FT | str:
    return format_value(status, "badge", domain="tax_return_status") if status else t("tax_return.not_prepared")


def _doc_link(row: dict) -> FT | str:
    """The line's document, linked; tax a journal moved with no document (an entry row) by its memo."""
    if row.get("kind") == "entry":
        return row.get("ref_id") or row["doc_id"]
    return A(row.get("ref_id") or row["doc_id"], href=safe_url(f"/docs/{row['doc_id']}"))


# ── S5: the list ────────────────────────────────────────────────────────────

async def _rows(token: str, listing: dict, rtype: str, status: str, period: str) -> list[dict]:
    """The stored returns the API filtered, with (no status filter) every module period of the
    listed types not prepared yet, newest first."""
    rows = list(listing["returns"])
    if not status:
        seen = {(r["type"], r["period"]) for r in rows}
        for kind in [k["type"] for k in listing["types"] if not rtype or k["type"] == rtype]:
            rows += [{"type": kind, "period": p["period"], "start": p["start"], "end": p["end"], "status": None}
                     for p in (await api.tax_return_periods(token, kind))["periods"]
                     if (kind, p["period"]) not in seen and (not period or p["period"] == period)]
    return sorted(rows, key=lambda r: (r.get("start") or "", r["type"]), reverse=True)


def _filters(listing: dict, rtype: str, status: str, period: str) -> FT:
    any_ = [("", t("tax_return.filter_any"))]
    return filter_panel(
        LIST,
        select_field("type", t("tax_return.th_return"),
                     any_ + [(k["type"], k.get("label") or k["type"]) for k in listing["types"]], rtype),
        select_field("status", t("th.status"),
                     any_ + [(s, display_enum(s, "tax_return_status")) for s in _STATUSES],
                     status),
        filter_field(t("th.period"), Input(type="text", name="period", value=period, cls="form-input form-input--sm",
                                           onchange="this.form.submit()"), field_id="tax-return-period"),
        reset_href=LIST,
    )


def _list_content(listing: dict, rows: list[dict]) -> FT:
    labels = {k["type"]: k.get("label") or k["type"] for k in listing["types"]}
    notes = [Div(p, cls="warning-banner") for p in listing.get("problems") or []]
    if listing.get("message"):
        notes.append(Div(listing["message"], " ", A(t("nav.modules"), href="/modules"), cls="empty-state-msg"))
    if not rows:
        return Div(*notes, P(t("tax_return.none_prepared"), cls="empty-state-msg"))
    return Div(*notes, _table(
        [t("tax_return.th_return"), t("th.period"), t("tax_return.th_start"), t("tax_return.th_end"), t("th.status")],
        [[labels.get(r["type"], r["type"]), A(r["period"], href=safe_url(_return_path(r["type"], r["period"]))),
          r.get("start") or EMPTY, r.get("end") or EMPTY, _status(r.get("status"))] for r in rows]))


# ── S6 and S7: one return ───────────────────────────────────────────────────

def _next_line(ret: dict) -> str:
    filed = ret.get("submitted")
    if ret.get("overlap") and not filed:
        return t("tax_return.next_overlap", type=ret["type"], period=ret["overlap"])
    if ret.get("in_flight"):
        return t("tax_return.next_in_flight_amend" if filed else "tax_return.next_in_flight", refs=", ".join(ret["in_flight"]))
    if ret.get("unclassified"):
        return t("tax_return.next_classify_amend" if filed else "tax_return.next_classify")
    if ret.get("unreconciled") or ret.get("unboxed"):
        return t("tax_return.next_reconcile_amend" if filed else "tax_return.next_reconcile")
    refused = ret.get("refusal")
    if refused and refused.get("message_key") != "tax_return.err_not_ended":
        return refusal_text(refused)
    if filed:
        return t("tax_return.next_amend")
    if not ret.get("status"):
        return t("tax_return.next_prepare")
    return t("tax_return.next_file", end=ret["end"]) if ret.get("fileable") else t("tax_return.next_wait", end=ret["end"])


def _actions(ret: dict) -> FT:
    """Prepare, Export, Mark filed (confirmed: filing is a statutory submission and cannot be
    undone) and, once filed, Amend with a reason. On a restored company's past period
    (``recovery``) the form also carries the box the person ticks once the tax authority's
    records match the ones shown (``_recovery_panel``). The filing or amending form carries its
    submission's key, new each time the return is shown: a refusal or a lost answer leaves
    the form on the page, so sending it again is the same submission."""
    path = _return_path(ret["type"], ret["period"])
    target = {"hx_target": "#tax-return", "hx_swap": "outerHTML"}
    digest = Input(type="hidden", name="digest", value=ret.get("digest") or "")
    key = operation_key_input()
    recovery = ret.get("recovery")
    confirm = Label(Input(type="checkbox", name="reconciled", value=recovery["fingerprint"], required=True),
                    " ", t("tax_return.recovery_confirm")) if recovery else ""
    parts = [Button(t("tax_return.btn_prepare"), cls="btn btn--secondary btn--sm", hx_post=f"{path}/prepare", **target),
             A(t("btn.export"), href=safe_url(f"{path}/export"), cls="btn btn--secondary btn--sm")]
    if ret.get("submitted"):
        parts.append(Form(digest, key, confirm, Input(type="text", name="reason", required=True, maxlength="500",
                                        placeholder=t("label.reason"), aria_label=t("label.reason"),
                                        cls="form-input form-input--sm"),
                          Button(t("tax_return.btn_amend"), type="submit", cls="btn btn--primary btn--sm"),
                          hx_post=f"{path}/amend", cls="inline-form", **target))
    else:
        parts.append(Form(digest, key, confirm, Button(t("tax_return.btn_file"), type="submit", cls="btn btn--primary btn--sm"),
                          hx_post=f"{path}/file", hx_confirm=t("tax_return.file_confirm", end=ret["end"]),
                          cls="inline-form", **target))
    return Div(*parts, cls="flex-row gap-sm mb-md")


def _recovery_panel(ret: dict, cur: str = "", typed: dict | None = None) -> FT | str:
    """A restored company's past period (``recovery``): the tax authority may hold a filing or
    amendment the backup does not, so the person checks its records, ticks the box on Mark filed
    or Amend (``_actions``), records here any submission made elsewhere (``_record_form``, with
    what a refused record carried kept as ``typed``), and records the answer to an
    unanswered one in Operations first: nothing more is recorded while the authority has not
    answered. While the return stands refused for a reason another submission is refused for too
    (``RECORD_REFUSED``: the page's next step names what to do instead), the form only corrects
    a submission it holds (``correcting``), and is not offered when it holds none. Each submission
    the return holds is listed as stored (``_history``) with its own answer:
    ``recovery.submissions`` ends with one position per held submission, in the same order."""
    recovery = ret.get("recovery")
    if not recovery:
        return ""
    explained = (t("tax_return.recovery_made", day=recovery["made"]) if recovery.get("made")
                 else t("tax_return.recovery_restored", day=recovery["day"]))
    held = [s for s in (ret.get("filed") or {}, *(ret.get("amendments") or [])) if s]
    sent = recovery.get("submissions") or []
    answers = sent[len(sent) - len(held):]
    waiting = (ret.get("authority") or {}).get("state") in OPEN_STATES
    closed = (ret.get("refusal") or {}).get("message_key") in RECORD_REFUSED
    correcting = [{"submission": s["submission"], "reference": _reference(s, a),
                   "acknowledgement": _acknowledgement(s, a), "day": s.get("date"),
                   "outcome": a["state"]} for s, a in zip(held, answers)] if closed else None
    return Div(
        P(explained, cls="hint"),
        _history(held, answers, cur) if held
        else P(t("tax_return.recovery_none"), cls="empty-state-msg"),
        Div(P(t("tax_return.record_waiting"), cls="hint"),
            A(t("tax_return.recovery_unanswered"), href=safe_url(f"{OPERATIONS_PATH}?state=outcome_unknown")))
        if waiting else "" if correcting == [] else _record_form(ret, typed, correcting),
        cls="warning-banner")


def _day(day: str | None) -> FT | str:
    return Time(format_value(day, "date"), datetime=day) if day else EMPTY


def _figures_text(boxes: list[dict] | None, cur: str) -> str:
    """A submission's box figures, each box with its base and its tax."""
    return "; ".join(f'{b["box"]}: {format_value(b["base"], "money", cur)} / {format_value(b["tax"], "money", cur)}'
                     for b in boxes or []) or EMPTY


def _history(held: list[dict], answers: list[dict], cur: str) -> FT:
    """The submissions the return holds, each as stored: the day it was submitted and, for one
    recorded by a person, the day it was recorded when another; the authority's reference (never
    the local operation) and the acknowledgement that tells it from another submission with the
    same reference; its answer and whether the authority sent it or a person recorded it;
    the figures submitted and, where they differ, the ones calculated now."""
    rows = []
    for s, answer in zip(held, answers):
        external = s.get("external") or {}
        recorded = external.get("recorded_on")
        source = ("tax_return.source_recorded" if external else
                  "tax_return.source_sent" if s.get("operation_id") else "tax_return.source_hand")
        rows.append([_day(s.get("date")), _reference(s, answer), _acknowledgement(s, answer) or EMPTY,
                     display_enum(answer["state"] or "", "statutory_operation") or EMPTY,
                     _day(recorded) if recorded != s.get("date") else EMPTY, t(source),
                     _figures_text(s.get("boxes"), cur),
                     _figures_text(s["calculated"], cur) if s.get("calculated") else EMPTY])
    return Div(_table([t("tax_return.record_submitted_on"), t("compliance.th_reference"),
                       t("tax_return.th_acknowledgement"), t("compliance.th_answer"),
                       t("tax_return.th_recorded_on"), t("th.source"), t("tax_return.th_submitted_figures"),
                       t("tax_return.th_calculated_figures")], rows), data_history="")


def _by_person(submission: dict, value: str | None) -> str | None:
    """``value``, a person recorded for ``submission``, marked as theirs where the submission was
    sent from here (its other identifiers came from the authority); a submission recorded as made
    elsewhere is a person's record throughout (``_history`` says so)."""
    return value and (value if submission.get("external") else f'{value} ({t("tax_return.source_recorded")})')


def _reference(submission: dict, answer: dict) -> str:
    """How the tax authority names a stored submission: the reference of one recorded as made
    elsewhere, else the ids its answer carries and beside them, marked as a person's, the
    reference recorded for it later; never the local operation."""
    supplement = (submission.get("supplement") or {}).get("reference")
    return ((submission.get("external") or {}).get("reference")
            or ", ".join([*(str(v) for v in (answer.get("ids") or {}).values()), *filter(None, [
                _by_person(submission, supplement)])]) or EMPTY)


def _acknowledgement(submission: dict, answer: dict) -> str | None:
    """The acknowledgement a person recorded for a stored submission, as its answer carries it
    (``returns._sent``), marked as theirs (``_by_person``)."""
    return _by_person(submission, answer.get("acknowledgement"))


def _box_row(box: dict) -> FT:
    """One box of the record form, every field editable, removable."""
    heads = (t("tax_return.th_box"), t("th.label"), t("tax_return.th_base"), t("tax_return.th_tax"))
    return Tr(*[Td(Input(type="text", name=k, value=box.get(k, ""), aria_label=h,
                         cls="form-input form-input--sm", **({"inputmode": "decimal"} if k in BOX_AMOUNTS else {})),
                   cls=NUM if k in BOX_AMOUNTS else None) for k, h in zip(BOX_FIELDS, heads)],
              Td(Button(t("btn.remove"), type="button", data_box_remove="", onclick="this.closest('tr').remove()",
                        cls="btn btn--ghost btn--sm")),
              data_box_row="", cls="data-row")


def _record_form(ret: dict, typed: dict | None = None, correcting: list[dict] | None = None) -> FT:
    """Record a submission made with the tax authority elsewhere: a filing while the return does
    not stand as submitted (``ret["submitted"]``, whatever was attempted before), else an
    amendment of its accepted submission (``recovery.accepted``), under the fingerprint of the
    recovered period shown (``reconciled``). The day, the reference, the acknowledgement that
    tells it apart from another submission with the same reference, and the answer, and either
    the box figures submitted then (the current ones filled in to edit, boxes added or removed
    for a return of another box set) or the confirmation that they were the figures shown
    (``figures_confirmed`` with their ``digest``). A form that comes back refused (``typed``: what
    the person entered, under the operation key it was sent with) stays open with it kept; the
    confirmation is left for the person to give again on the figures shown now. What it was
    sent as is kept too: its kind, the submission it amends and the one it was said to be
    (``target``), never recomputed from the return as it stands now. When the return holds the
    submission it states, the form says so and records under it (``identified``); when it may be
    one of several, or differs from one as sent, the person chooses (``choices``). A form that
    may only correct (``correcting``: the held submissions) asks which one, never another."""
    path = _return_path(ret["type"], ret["period"])
    recovery = ret["recovery"]
    kept = typed or {}
    kind = kept.get("kind") or ("amended" if ret.get("submitted") else "filed")
    amends = kept.get("amends") if kept.get("kind") else recovery.get("accepted")
    choices = kept.get("choices") or ([] if kept.get("target") else correcting or [])
    answers = [(s, display_enum(s, "statutory_operation")) for s in SUBMITTED]
    head = Thead(Tr(Th(t("tax_return.th_box")), Th(t("th.label")), Th(t("tax_return.th_base"), cls=NUM),
                    Th(t("tax_return.th_tax"), cls=NUM), Th("")))
    add = ("var f=this.closest('form');"
           "f.querySelector('tbody').appendChild(f.querySelector('template').content.cloneNode(true))")
    return Details(Summary(t("tax_return.record_title"), cls="btn btn--secondary btn--sm"), Form(
        operation_key_input(kept.get(FIELD) or ""),
        Input(type="hidden", name="kind", value=kind),
        Input(type="hidden", name="reconciled", value=recovery["fingerprint"]),
        Input(type="hidden", name="amends", value=amends or "") if kind == "amended" else "",
        P(t("tax_return.err_record_existing"), cls="flash flash--warning") if kept.get("identified") else "",
        Input(type="hidden", name="target", value=kept["target"]) if kept.get("target") and not choices else "",
        _record_choice(choices, another=correcting is None) if choices else "",
        Input(type="hidden", name="digest", value=ret.get("digest") or ""),
        Label(t("tax_return.record_submitted_on"), Input(type="date", name="submitted_on", required=True,
                                                         value=kept.get("submitted_on") or "", cls="form-input")),
        Label(t("compliance.th_reference"), Input(type="text", name="reference", required=True, maxlength="200",
                                                  value=kept.get("reference") or "", cls="form-input")),
        Label(t("tax_return.record_acknowledgement"), Input(type="text", name="acknowledgement", maxlength="200",
                                                            value=kept.get("acknowledgement") or "",
                                                            cls="form-input")),
        Label(t("compliance.th_answer"), Select(*[Option(text, value=key, selected=key == kept.get("outcome"))
                                                  for key, text in answers], name="outcome", cls="form-input")),
        Label(Input(type="checkbox", name="figures_confirmed", value="1"), " ", t("tax_return.record_confirmed")),
        P(t("tax_return.record_boxes"), cls="hint"),
        Div(Table(head, Tbody(*[_box_row(b) for b in (ret["boxes"] if typed is None else typed["boxes"])]),
                  cls="data-table"),
            cls="table-scroll-wrap"),
        Template(_box_row({})),
        Button(t("tax_return.record_add_box"), type="button", data_box_add="", onclick=add,
               cls="btn btn--secondary btn--sm"),
        Button(t("tax_return.record_title"), type="submit", cls="btn btn--primary btn--sm"),
        hx_post=f"{path}/record", hx_target="#tax-return", hx_swap="outerHTML", cls="form-stack"),
        open=typed is not None)


def _record_choice(held: list[dict], another: bool = True) -> FT:
    """Which submission a record is: one of the held ones named, or (``another``) another."""
    def option(value: str, text: str) -> FT:
        return Label(Input(type="radio", name="target", value=value, required=True), " ", text)
    return Fieldset(Legend(t("tax_return.record_choice")),
                    *[option(h["submission"], ", ".join(
                        [str(h[k]) for k in ("reference", "acknowledgement", "day") if h.get(k)]
                        + ([display_enum(h["outcome"], "statutory_operation")] if h.get("outcome") else [])))
                      for h in held],
                    option("new", t("tax_return.record_another")) if another else "", cls="form-stack")


def _boxes(ret: dict, cur: str, box: dict | None) -> FT:
    if not any(b["base"] or b["tax"] for b in ret["boxes"]):
        return P(t("tax_return.no_documents"), cls="empty-state-msg")
    path = _return_path(ret["type"], ret["period"])
    parts = [_table([t("tax_return.th_box"), t("th.label"), t("tax_return.th_base"), t("tax_return.th_tax")],
                    [[A(b["box"], href=safe_url(href(path, {"box": b["box"]}))), b["label"],
                      format_value(b["base"], "money", cur), format_value(b["tax"], "money", cur)] for b in ret["boxes"]],
                    {2, 3})]
    if box:
        parts += [H3(t("tax_return.box_lines", box=box["box"], label=box["label"])),
                  _unmark_bar(ret, "tax-return-box"),
                  _lines_table("tax-return-box", box["lines"],
                               lambda r: [_doc_link(r), _line_label(r), format_value(r["base"], "money", cur),
                                          format_value(r["tax"], "money", cur)],
                               [t("th.document"), t("th.line"), t("tax_return.th_base"), t("tax_return.th_tax")], {2, 3})]
    return Div(*parts)


def _line_label(row: dict) -> str:
    """Where a return line's tax sits on its document: the line number, the shipping, the
    document's own taxes, a payment it was withheld from, or a journal entry that moved it with no line to carry it."""
    return {"shipping": t("field.shipping"), "document": t("tax_return.line_document_tax"),
            "payment": t("acct.soa_kind_payment"), "entry": t("acct.soa_kind_journal")}.get(
        row.get("source"), str(row["line_index"] + 1))


def _line_box(row: dict) -> FT:
    return Td(Input(type="checkbox", name="selected", value=f"{row['doc_id']}|{row['line_index']}", cls="bulk-select"),
              cls="col-checkbox")


def _lines_table(table_id: str, rows: list[dict], cells, head: list, numeric: set[int]) -> FT:
    """A table of return lines with row checkboxes for the bulk toolbar above it."""
    def _cell(n, v):
        return Td(v, cls="cell--number") if n in numeric else Td(v)
    return Div(Table(
        Thead(Tr(select_all_th(), *[Th(h, cls="cell--number") if n in numeric else Th(h) for n, h in enumerate(head)])),
        Tbody(*[Tr(_line_box(r), *[_cell(n, v) for n, v in enumerate(cells(r))], cls="data-row") for r in rows]),
        cls="data-table", id=f"{table_id}-table"), cls="table-scroll-wrap", id=table_id)


def _digest_field(ret: dict) -> FT:
    return Input(type="hidden", name="digest", value=ret.get("digest") or "", cls="bulk-field")


def _unmark_bar(ret: dict, table_id: str) -> FT:
    """The bulk toolbar that takes the classification or exclusion off the ticked lines of ``table_id``."""
    return bulk_toolbar(table_id, [{
        "value": "unmark", "label": t("tax_return.btn_unmark"), "method": "post",
        "url": f"{_return_path(ret['type'], ret['period'])}/lines/unmark", "target": "#tax-return",
        "swap": "outerHTML"}], [_digest_field(ret)])


def _unclassified(ret: dict, cur: str, codes: list[dict]) -> FT:
    path = _return_path(ret["type"], ret["period"])
    head = [t("th.document"), t("th.line"), t("tax_return.th_base"), t("tax_return.th_tax")]
    parts = [H3(t("tax_return.unclassified_title"))]
    if ret["unclassified"]:
        fields = [_digest_field(ret),
                  searchable_select("code_id", [(c["id"], c.get("name") or c["id"]) for c in codes],
                                    placeholder=t("th.code"), aria_label=t("th.code"), cls_extra="bulk-field"),
                  Input(type="text", name="reason", maxlength="500", placeholder=t("label.reason"),
                        aria_label=t("label.reason"), cls="form-input form-input--sm bulk-field")]
        actions = [{"value": a, "label": label, "method": "post", "url": f"{path}/lines/{a}",
                    "target": "#tax-return", "swap": "outerHTML", "fields": True}
                   for a, label in (("classify", t("tax_return.btn_classify")), ("exclude", t("tax_return.btn_exclude")))]
        parts += [P(t("tax_return.unclassified_hint"), cls="text-muted"),
                  bulk_toolbar("tax-return-unclassified", actions, fields),
                  _lines_table("tax-return-unclassified", ret["unclassified"],
                               lambda r: [_doc_link(r), _line_label(r), format_value(r["base"], "money", cur),
                                          format_value(r["tax"], "money", cur)], head, {2, 3})]
    else:
        parts.append(P(t("tax_return.all_classified"), cls="text-muted"))
    if ret["excluded"]:
        parts += [H3(t("tax_return.excluded_title")),
                  _unmark_bar(ret, "tax-return-excluded"),
                  _lines_table("tax-return-excluded", ret["excluded"],
                               lambda r: [_doc_link(r), _line_label(r), r.get("reason") or EMPTY],
                               [t("th.document"), t("th.line"), t("label.reason")], set())]
    if ret["unboxed"]:
        amend = "_amend" if ret.get("submitted") else ""
        parts += [H3(t("tax_return.no_box_title")), P(t("tax_return.no_box_hint" + amend), cls="text-muted"),
                  _unmark_bar(ret, "tax-return-no-box"),
                  _lines_table("tax-return-no-box", ret["unboxed"],
                               lambda r: [_doc_link(r), _line_label(r), format_value(r["tax"], "money", cur),
                                          t(f"tax_return.no_box_step_{r['step']}{amend}", start=ret["start"], end=ret["end"],
                                            place=t("page.period_lock"))],
                               [t("th.document"), t("th.line"), t("tax_return.th_tax"), t("th.step")], {2})]
    return Div(*parts)


def _certificates(ret: dict, cur: str) -> FT:
    if not ret["certificates_missing"]:
        return Div()
    return Div(H3(t("tax_return.certificates_title")), _table(
        [t("th.document"), t("tax_return.th_payment_date"), t("th.code"), t("tax_return.th_amount"), t("th.status")],
        [[_doc_link(r), r.get("payment_date") or EMPTY, r.get("code_id") or EMPTY,
          format_value(r.get("amount"), "money", cur),
          format_value("missing", "badge", domain="tax_return_certificate")] for r in ret["certificates_missing"]],
        {3}))


def _reconciliation(ret: dict, cur: str) -> FT:
    rec = ret.get("reconciliation")
    if not rec:
        return Div()
    return Div(H3(t("tax_return.reconciliation_title")), _table(
        ["", t("tax_return.th_boxes"), t("tax_return.excluded_title"), t("tax_return.th_settled"),
         t("tax_return.th_ledger")],
        [[label, *(format_value(rec[name][k], "money", cur) for k in ("boxes", "excluded", "settled", "ledger"))]
         for name, label in (("tax_output", t("tax_return.output_tax")), ("tax_input", t("tax_return.input_tax")))],
        {1, 2, 3, 4}))


def _authority(ret: dict) -> FT | str:
    """Where the return's newest filing stands with the tax authority, when one was sent."""
    authority = ret.get("authority")
    if not authority:
        return ""
    state = authority["state"]
    if state == "accepted":
        return P(t("compliance.doc_accepted", ids=", ".join(authority["ids"].values())), cls="badge badge--active")
    if state == "rejected":
        return P(t("compliance.return_amendment_rejected" if ret.get("submitted") else "compliance.return_rejected",
                   message=authority["message"]), cls="badge badge--amber")
    if state == "outcome_unknown":
        return P(t("compliance.restored_unanswered", operation=ret["restored_from"]) if ret.get("restored_from")
                 else t("compliance.op_no_answer"), cls="badge badge--amber")
    return P(t("compliance.issue_sending"), cls="badge badge--amber")


def _amendments(ret: dict, cur: str) -> FT:
    if not ret.get("amendments"):
        return Div()
    return Div(H3(t("tax_return.amendments_title")), _table(
        [t("th.date"), t("label.reason")], [[a.get("date") or EMPTY, a.get("reason") or EMPTY]
                                             for a in reversed(ret["amendments"])]))


def _return_section(ret: dict, cur: str, codes: list[dict], box: dict | None = None, error: str = "",
                    typed: dict | None = None, notice: str = "") -> FT:
    """The return's page body; ``typed`` keeps what a refused record carried (``_recovery_panel``),
    ``notice`` says what an action did."""
    return Div(
        Div(error, cls="error-banner") if error else "",
        P(notice, cls="flash flash--success") if notice else "",
        P(_status(ret.get("status")), " ", str(ret["start"]), " -- ", str(ret["end"]), cls="text-muted"),
        P(_next_line(ret), cls="hint"),
        _recovery_panel(ret, cur, typed),
        _authority(ret),
        _actions(ret),
        _boxes(ret, cur, box),
        _unclassified(ret, cur, codes),
        _certificates(ret, cur),
        _reconciliation(ret, cur),
        _amendments(ret, cur),
        id="tax-return",
    )


async def _context(token: str) -> tuple[str, list[dict]]:
    """The company currency and its tax codes, for the money cells and the Classify picker."""
    company = await api.get_company(token)
    return company.get("currency") or "", await api.get_taxes(token)


async def _detail(request: Request, token: str, rtype: str, period: str, box: str | None = None,
                  error: str = "") -> FT:
    """The return's page, with ``error`` above its figures when an action was refused."""
    try:
        ret = await api.tax_return(token, rtype, period)
        lines = await api.tax_return(token, rtype, period, box) if box else None
        content = _return_section(ret, *await _context(token), lines, error)
    except APIError as e:
        content = _error(e)
    crumbs = breadcrumbs([(t("page.reports"), "/reports"), (t("page.tax_returns"), href(LIST, {"type": rtype})),
                          (f"{rtype} {period}", None)])
    return await _page(request, crumbs, page_header(f"{rtype} {period}"), content, title=page_title("page.tax_returns"))


def setup_routes(app):

    @app.get(LIST)
    async def tax_returns_list(request: Request):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        q = request.query_params
        rtype, status, period = q.get("type", ""), q.get("status", ""), q.get("period", "")
        params = {k: v for k, v in (("type", rtype), ("status", status), ("period", period)) if v}
        try:
            listing = await api.tax_returns(token, params)
            content = Div(_filters(listing, rtype, status, period),
                          _list_content(listing, await _rows(token, listing, rtype, status, period)))
        except APIError as e:
            content = _error(e)
        crumbs = breadcrumbs([(t("page.reports"), "/reports"), (t("page.tax_returns"), None)])
        return await _page(request, crumbs, list_page_header(t("page.tax_returns"), summary=t("tax_return.summary")),
                           content, title=page_title("page.tax_returns"))

    @app.get(_ROUTE)
    async def tax_return_detail(request: Request, rtype: str, period: str):
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        return await _detail(request, token, rtype, period, request.query_params.get("box") or None)

    async def _answer(request: Request, rtype: str, period: str, action: str, body: dict | None, form=None,
                      typed: dict | None = None):
        """The return section after ``action``, or the refusal as the page's error text. A
        submission (``form`` given) is sent under the key its form carried. A record refused
        because the period's history or its figures changed since the page was shown
        (``_REFRESHED``), naming a submission it already holds (``_IDENTIFY``), or one the
        return cannot take as it stands (``RECORD_REFUSED``: its refusal names what to do), comes back
        as the refreshed return with the refusal above it and what was entered kept as
        ``typed``, to review before recording again: nothing is recorded until the person sends
        it for the return as it stands now. A held submission the record was found to be is
        not an error: the form says it updates that one (``identified``). A record says
        whether it was already held, updated one or added one (``result``)."""
        token = _token(request)
        try:
            if form is not None:
                body = {**body, FIELD: required_operation_key(form)}
            ret = await api.tax_return_action(token, rtype, period, action, body)
            result = ret.get("result") if action == "record" else None
            return _return_section(ret, *await _context(token),
                                   notice=t(f"tax_return.record_{result}") if result else "")
        except APIError as e:
            found = (e.data or {}).get("message_key")
            if typed is None or found not in (*_REFRESHED, *_IDENTIFY, *RECORD_REFUSED):
                return api.refusal_response(e)
            held = (e.data or {}).get("held") or []
            refused = "" if found == "tax_return.err_record_existing" else api.error_message(e)
            typed = {**typed, "choices": held if found in _CHOOSE else [],
                     **({"identified": True, "target": held[0]["submission"]}
                        if found == "tax_return.err_record_existing" else {})}
        try:
            ret = await api.tax_return(token, rtype, period)
        except APIError as e:
            return api.refusal_response(e)
        return _return_section(ret, *await _context(token), error=refused, typed=typed)

    def _confirmed(form) -> dict:
        """The person's confirmation that the tax authority's records match, when ticked."""
        return {"reconciled": form["reconciled"]} if form.get("reconciled") else {}

    @app.post(_ROUTE + "/prepare")
    async def tax_return_prepare(request: Request, rtype: str, period: str):
        return await _answer(request, rtype, period, "prepare", None)

    @app.post(_ROUTE + "/file")
    async def tax_return_file(request: Request, rtype: str, period: str):
        form = await request.form()
        return await _answer(request, rtype, period, "file", {"digest": form.get("digest") or "", **_confirmed(form)},
                             form)

    @app.post(_ROUTE + "/amend")
    async def tax_return_amend(request: Request, rtype: str, period: str):
        form = await request.form()
        return await _answer(request, rtype, period, "amend", {"digest": form.get("digest") or "",
                                                               "reason": form.get("reason") or "", **_confirmed(form)},
                             form)

    @app.post(_ROUTE + "/record")
    async def tax_return_record(request: Request, rtype: str, period: str):
        """A submission made with the tax authority elsewhere, as the record form states it."""
        form = await request.form()
        columns = [form.getlist(k) for k in BOX_FIELDS]
        typed = [dict(zip(BOX_FIELDS, row)) for row in zip(*columns)]
        confirmed = bool(form.get("figures_confirmed"))
        if not confirmed and (len({len(c) for c in columns}) > 1
                              or any(not (b["box"] and b["base"] and b["tax"]) for b in typed)):
            return PlainTextResponse(t("tax_return.err_record_rows"), status_code=422)
        body = {k: form.get(k) or None for k in RECORD_FIELDS}
        figures = {"figures_confirmed": True, "digest": form.get("digest") or None} if confirmed else {"boxes": typed}
        return await _answer(request, rtype, period, "record",
                             {**{k: v for k, v in body.items() if v is not None}, **figures}, form,
                             {**body, "boxes": typed, FIELD: form.get(FIELD)})

    @app.post(_ROUTE + "/lines/{action}")
    async def tax_return_lines(request: Request, rtype: str, period: str, action: str):
        """Classify, exclude or unmark every ticked line, one after another: each mark changes
        the return, so the next one carries the digest the last answer gave."""
        if action not in _LINE_ACTIONS:
            return Response(status_code=404)
        token, form = _token(request), await request.form()
        digest, ret = form.get("digest") or "", None
        extra = {"classify": {"code_id": form.get("code_id") or None},
                 "exclude": {"reason": form.get("reason") or ""}, "unmark": {}}[action]
        try:
            for picked in form.getlist("selected"):
                doc_id, _, index = str(picked).rpartition("|")
                ret = await api.tax_return_action(token, rtype, period, f"lines/{action}", {
                    "doc_id": doc_id, "line_index": int(index) if index.isdigit() else -1, "digest": digest, **extra})
                digest = ret["digest"]
        except APIError as e:
            if ret is None:
                return api.refusal_response(e)
            # The lines before the refused one are marked: show them with the refusal.
            api.raise_if_signed_out(e)
            return _return_section(ret, *await _context(token), error=api.error_message(e))
        return _return_section(ret or await api.tax_return(token, rtype, period), *await _context(token))

    @app.get(_ROUTE + "/export")
    async def tax_return_export(request: Request, rtype: str, period: str):
        token = _token(request)
        try:
            r = await api.tax_return_export(token, rtype, period)
        except APIError as e:
            api.raise_if_signed_out(e)
            return await _detail(request, token, rtype, period, error=api.error_message(e))
        return Response(r.content, media_type=inert_media_type(r.headers.get("content-type")),
                        headers={"Content-Disposition": r.headers.get("content-disposition", "attachment")})
