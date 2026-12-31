# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The bank page (/accounting/reconcile/bank/{bank_id}), the bank list it is reached
from, and the client's Questions page. Every action calls the bank statement API and
re-renders what it changed: one line, the preview, or the page body."""

from __future__ import annotations

import json
from urllib.parse import quote

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

import ui.api_client as api
from ui.api_client import APIError
from ui.assets import static_url
from ui.components.attrs import hx_vals
from ui.components import bank_groups as BG
from ui.components.bank_groups import bank_url
from ui.components.encode import safe_url
from ui.components.funds import chosen_fund, funds_in_use
from ui.components.shell import base_shell, flash, load_error, no_access_banner, page_header, page_title, error_flash, refusal_line
from ui.components.table import EMPTY
from ui.config import get_token as _token
from ui.i18n import refusal_text, t

_QUESTION_STATUSES = ("open", "answered", "all")
# What the import takes of a line as read (the API's StatementLineIn); the rest of a
# previewed line is worked out again by the review.
_LINE_FIELDS = ("line_date", "description", "amount", "reference", "raw_balance", "fitid", "source",
                "counterparty_account", "raw_csv_row", "flags")


def _login() -> Response:
    return RedirectResponse("/login", status_code=302)


async def _no_access(request: Request, e: APIError, title: str) -> FT:
    return await base_shell(page_header(title), no_access_banner(e), title=page_title("nav.reconcile"),
                            nav_active="reconcile", request=request)


def _view(value: str | None) -> str:
    return value if value in BG.VIEWS else "open"


async def _choices(token: str, bank_id: str) -> tuple[list[tuple[str, str]], list[dict] | None]:
    """What the answer and split forms offer: the answers, and the funds when the company
    has funds turned on."""
    chart = (await api.get_chart(token)).get("items", [])
    banks = (await api.get_bank_accounts(token)).get("items", [])
    funds = await funds_in_use(token, (await api.get_company(token)).get("settings") or {})
    return BG.answer_options(chart, banks, bank_id), funds


async def _body(token: str, bank: dict, view: str, q: str, *, outcome: str = "", bulk_outcome: FT | str | None = None,
                undo_ids: list[str] | None = None, table: dict | None = None) -> FT:
    """The page under its header: actions, counts, statements, views, search, the bulk
    toolbar, the groups, the panel templates and the drop for the next statement."""
    bank_id, cur = bank["id"], bank.get("currency")
    table = table or await api.bank_groups(token, bank_id, view=view, q=q)
    return Div(
        flash(outcome, "info") if outcome else None,
        Div(*BG.page_actions(bank_id, view, q), cls="bank-actions-bar screen-only"),
        BG.summary_line(table, cur),
        BG.counted_entries(table, bank_id, cur, view, q),
        BG.statements_strip(table["statements"], bank, view, q),
        BG.view_links(bank_id, view, q),
        BG.search_form(bank_id, view, q),
        BG.bulk_toolbar(bank_id, cur, view, q, bulk_outcome, undo_ids),
        BG.group_table(table, bank_id, cur),
        *BG.panel_templates(bank, *await _choices(token, bank_id)),
        Details(Summary(t("bank.drop_another")), BG.drop_zone(bank_id), cls="screen-only"),
        id="bank-body", data_bank=bank_id)


async def _fresh_line(token: str, bank: dict, line_id: str, notice: FT | None = None) -> FT | None:
    table = await api.bank_groups(token, bank["id"], view="all")
    for g in table["groups"]:
        for line in g["lines"]:
            if line["id"] == line_id:
                return BG.line_row(line, bank["id"], bank.get("currency"), group_key=g["key"], notice=notice)
    return None


def _line_response(row: FT | None, line_id: str) -> Response:
    """The line re-rendered in its place, wherever the request was sent from."""
    from ui.components.encode import html_response
    return html_response(row if row is not None else Div(), headers={
        "HX-Retarget": f"#bank-line-{line_id}", "HX-Reswap": "outerHTML"})


def setup_routes(app):

    @app.get("/accounting/reconcile/start")
    async def bank_list(request: Request):
        """Every bank with its balance and its page; with no bank, how to add one."""
        token = _token(request)
        if not token:
            return _login()
        try:
            banks = [b for b in (await api.get_bank_accounts(token)).get("items", []) if b.get("is_active", True)]
        except APIError as e:
            if e.status == 401:
                return _login()
            if e.status == 403:
                return await _no_access(request, e, t("bank.list_title"))
            return await base_shell(page_header(t("bank.list_title")), load_error(api.error_message(e)),
                                    title=page_title("bank.list_title"), nav_active="reconcile", request=request)
        rows = [Div(A(f"{b['bank_name']} {b.get('account_number') or ''}".strip(), href=bank_url(b["id"]),
                      cls="bank-list__name"),
                    Span(b.get("currency") or EMPTY, cls="text-muted"),
                    Span(BG.money(b.get("balance"), b.get("currency")), cls="bank-cell--money"),
                    A(t("recon.history"), href=f"/accounting/reconcile/history/{quote(b['id'], safe='')}",
                      cls="btn btn--ghost btn--sm"),
                    cls="bank-list__row") for b in banks]
        add = A(t("acct.add_bank_account"), href="/settings/accounting?tab=bank-accounts", cls="btn btn--secondary")
        return await base_shell(
            page_header(t("bank.list_title"), add),
            *BG.page_flashes(request.query_params),
            P(t("bank.list_intro"), cls="text-muted") if banks else P(t("acct.no_bank_accounts_configured"), cls="empty-state"),
            Div(*rows, cls="bank-list settings-card") if rows else None,
            title=page_title("bank.list_title"), nav_active="reconcile", request=request)

    @app.get("/accounting/reconcile/bank/{bank_id}")
    async def bank_page(request: Request, bank_id: str):
        token = _token(request)
        if not token:
            return _login()
        view, q = _view(request.query_params.get("view")), request.query_params.get("q", "").strip()
        job = request.query_params.get("preview", "").strip()
        try:
            bank = await api.get_bank_account(token, bank_id)
            if job:
                body = Div(BG.preview_loading(bank_id, job), id="bank-body")
            else:
                table = await api.bank_groups(token, bank_id, view=view, q=q)
                if not table["statements"] and not request.query_params.get("start"):
                    body = Div(BG.drop_zone(bank_id), id="bank-body")
                else:
                    body = await _body(token, bank, view, q, table=table)
        except APIError as e:
            if e.status == 401:
                return _login()
            if e.status == 403:
                return await _no_access(request, e, t("nav.reconcile"))
            return RedirectResponse("/accounting/reconcile/start?msg=" + quote(str(e.detail), safe=""), status_code=302)
        return await base_shell(
            page_header(t("bank.page_title", bank=bank.get("bank_name", "")),
                        A(t("btn.back"), href="/accounting/reconcile/start", cls="btn btn--secondary"),
                        summary=t("bank.page_intro")),
            *BG.page_flashes(request.query_params),
            BG.relabel_notice(bank, bank_url(bank_id)),
            body,
            Script(src=static_url("bank-page.js")),
            title=page_title("nav.reconcile"), nav_active="reconcile", request=request)

    @app.post("/accounting/reconcile/bank/{bank_id}/drop")
    async def drop(request: Request, bank_id: str):
        """Upload the dropped files and start reading them; the preview follows the job."""
        token = _token(request)
        if not token:
            return _login()
        from celerp.ai.files import upload_content_type

        form = await request.form()
        files = []
        for f in form.getlist("files"):
            if getattr(f, "filename", ""):
                files.append((f.filename, await f.read(), upload_content_type(f.filename, f.content_type)))
        back = bank_url(bank_id)
        if not files:
            return RedirectResponse(back + "?msg=" + quote(t("bank.err_no_file"), safe=""), status_code=303)
        try:
            ids = (await api.bank_files(token, files))["file_ids"]
            job = await api.read_statement(token, {"file_ids": ids, "bank_id": bank_id,
                                                   "idempotency_key": str(form.get("idempotency_key") or BG.new_key())})
        except APIError as e:
            if e.status == 401:
                return _login()
            return RedirectResponse(back + "?msg=" + quote(str(e.detail), safe=""), status_code=303)
        return RedirectResponse(back + "?preview=" + quote(job["job_id"], safe=""), status_code=303)

    @app.get("/accounting/reconcile/bank/{bank_id}/preview/{job_id}")
    async def preview(request: Request, bank_id: str, job_id: str):
        token = _token(request)
        if not token:
            return _login()
        try:
            return BG.statement_preview(bank_id, job_id, await api.statement_preview(token, job_id))
        except APIError as e:
            if e.status == 409:
                return BG.preview_loading(bank_id, job_id)
            return error_flash(e)

    @app.get("/accounting/reconcile/bank/{bank_id}/preview/{job_id}/cell")
    async def preview_cell(request: Request, bank_id: str, job_id: str):
        p = request.query_params
        field = p.get("field", "")
        if field not in dict(BG.PREVIEW_FIELDS):
            return Response(status_code=400)
        return BG.header_cell(bank_id, job_id, int(p.get("idx", "0") or 0), field, p.get("value") or None,
                              p.get("state") or BG.preview_state([], None, None))

    def _state(form) -> tuple[list[dict], dict | None, dict | None] | None:
        """The headers, column map and answers the preview carried; None when the form's state is
        not one the preview rendered."""
        try:
            state = json.loads(str(form.get("state") or "{}"))
            headers, column_map, reading = state.get("headers") or [], state.get("column_map"), state.get("reading")
        except (ValueError, AttributeError):
            return None
        if not (isinstance(headers, list) and all(isinstance(h, dict) for h in headers)
                and all(v is None or isinstance(v, dict) for v in (column_map, reading))):
            return None
        return headers, column_map, reading

    @app.post("/accounting/reconcile/bank/{bank_id}/preview/{job_id}")
    async def preview_edit(request: Request, bank_id: str, job_id: str):
        """Re-check the statements with one header figure changed, or a tabular file with
        its columns named; nothing is written."""
        token = _token(request)
        if not token:
            return _login()
        form = await request.form()
        state, idx = _state(form), str(form.get("idx", "0")) or "0"
        if state is None or not idx.isdigit():
            return Response(status_code=400)
        (headers, column_map, reading), field, idx = state, str(form.get("field", "")), int(idx)
        if field in dict(BG.PREVIEW_FIELDS) and 0 <= idx < len(headers):
            headers[idx][field] = str(form.get("value", "")).strip() or None
        named = {str(v): k[4:] for k, v in form.multi_items() if k.startswith("map_") and v != "ignore"}
        if named:
            column_map = named
        if answers := {k: str(form[k]) for k in BG.READING_FIELDS if form.get(k)}:
            file_id = str(form.get("file_id", ""))
            reading = {**(reading or {}), file_id: {**((reading or {}).get(file_id) or {}), **answers}}
        try:
            found = await api.statement_preview(token, job_id, [{"header": h} for h in headers], column_map,
                                                reading)
        except APIError as e:
            return error_flash(e)
        return BG.statement_preview(bank_id, job_id, found)

    @app.post("/accounting/reconcile/bank/{bank_id}/preview/{job_id}/import")
    async def preview_import(request: Request, bank_id: str, job_id: str):
        token = _token(request)
        if not token:
            return _login()
        form = await request.form()
        if (state := _state(form)) is None:
            return Response(status_code=400)
        headers, column_map, reading = state
        statements = [{"header": h} for h in headers]
        ticks = {tuple(v.split(":")) for v in form.getlist("tick")}
        try:
            if ticks:
                # Lines left out as possible repeats and ticked in: send the statements' lines as
                # read with those ticked; every other line keeps the review's choice.
                found = await api.statement_preview(token, job_id, statements, column_map, reading)
                for i, (st, read) in enumerate(zip(statements, found["statements"])):
                    st["lines"] = [{**{k: l.get(k) for k in _LINE_FIELDS},
                                    **({"ticked": True} if (str(i), str(j)) in ticks else {})}
                                   for j, l in enumerate(read["lines"])]
            out = await api.import_statement(token, {"job_id": job_id, "bank_id": bank_id, "statements": statements,
                                                     "column_map": column_map, "reading": reading,
                                                     "idempotency_key": str(form.get("idempotency_key"))})
            outcome = BG.partial_import(out)
        except APIError as e:
            outcome = error_flash(e)
        if outcome is not None:
            # What was refused stays on screen with the review re-read; when that read is refused
            # too, the refusal alone (as the preview edit answers one).
            try:
                return Div(outcome, BG.statement_preview(
                    bank_id, job_id, await api.statement_preview(token, job_id, statements, column_map, reading)))
            except APIError:
                return outcome
        return Response(status_code=204, headers={"HX-Redirect": bank_url(bank_id) + "?view=all"})

    async def _page_action(request: Request, bank_id: str, action: str) -> FT | Response:
        token = _token(request)
        if not token:
            return _login()
        form = await request.form()
        view, q = _view(str(form.get("view", ""))), str(form.get("q", "")).strip()
        bank = await api.get_bank_account(token, bank_id)
        try:
            out = await api.bank_action(token, bank_id, action, {"idempotency_key": str(form.get("idempotency_key"))})
        except APIError as e:
            return await _body(token, bank, view, q, outcome=str(e.detail))
        if action == "suggest":
            outcome = out["summary"]
        else:
            stopped = out.get("stopped_at") or {}
            outcome = " ".join(filter(None, [t("bank.completed", n=len(out.get("completed") or [])),
                                             refusal_text(stopped.get("reason"))]))
        return await _body(token, bank, view, q, outcome=outcome)

    @app.post("/accounting/reconcile/bank/{bank_id}/suggest")
    async def suggest(request: Request, bank_id: str):
        return await _page_action(request, bank_id, "suggest")

    @app.post("/accounting/reconcile/bank/{bank_id}/complete")
    async def complete(request: Request, bank_id: str):
        return await _page_action(request, bank_id, "complete")

    @app.post("/accounting/reconcile/bank/{bank_id}/post-ticked")
    async def post_ticked(request: Request, bank_id: str):
        """Post the ticked lines with their groups' suggestions; the outcome and its Undo
        sit in the bulk toolbar."""
        token = _token(request)
        if not token:
            return _login()
        form = await request.form()
        view, q = _view(str(form.get("view", ""))), str(form.get("q", "")).strip()
        bank = await api.get_bank_account(token, bank_id)
        keys, line_ids = [str(k) for k in form.getlist("group_key")], [str(i) for i in form.getlist("line_id")]
        versions = dict(zip(line_ids, [str(v) for v in form.getlist("version")]))
        if not keys or not line_ids:
            return await _body(token, bank, view, q, bulk_outcome=t("bank.nothing_ticked"))
        try:
            out = await api.bank_action(token, bank_id, "resolve", {
                "accept": {"group_keys": keys, "line_ids": line_ids, "versions": versions},
                "idempotency_key": str(form.get("idempotency_key"))})
        except APIError as e:
            return await _body(token, bank, view, q, bulk_outcome=refusal_line(e))
        done = [r["line_id"] for r in out["results"] if r["ok"]]
        refused = [r for r in out["results"] if not r["ok"]]
        instead = sum(1 for r in out["results"] if r.get("matched_instead"))
        text = " ".join([t("bank.posted_outcome", n=len(done)),
                         *([t("bank.matched_instead", n=instead)] if instead else []),
                         *([t("bank.posted_refused", n=len(refused), reason=refusal_text(refused[0]["reason"]))] if refused else [])])
        return await _body(token, bank, view, q, bulk_outcome=text, undo_ids=done)

    @app.post("/accounting/reconcile/bank/{bank_id}/unmatch")
    async def unmatch(request: Request, bank_id: str):
        """Undo posted lines: one line in its place, or the bulk toolbar's lines with the body."""
        token = _token(request)
        if not token:
            return _login()
        form = await request.form()
        ids = [str(i) for i in form.getlist("line_id")]
        bank = await api.get_bank_account(token, bank_id)
        whole = "view" in form
        try:
            await api.bank_action(token, bank_id, "unmatch", {"line_ids": ids,
                                                              "idempotency_key": str(form.get("idempotency_key"))})
        except APIError as e:
            if whole:
                return await _body(token, bank, _view(str(form.get("view"))), str(form.get("q", "")),
                                   bulk_outcome=refusal_line(e))
            return _line_response(await _fresh_line(token, bank, ids[0], error_flash(e)), ids[0])
        if whole:
            return await _body(token, bank, _view(str(form.get("view"))), str(form.get("q", "")),
                               bulk_outcome=t("bank.undone", n=len(ids)))
        return _line_response(await _fresh_line(token, bank, ids[0]), ids[0])

    @app.post("/accounting/reconcile/bank/{bank_id}/statement/{session_id}/{action}")
    async def statement_action(request: Request, bank_id: str, session_id: str, action: str):
        """Reopen a completed statement, write off an open one's difference within
        tolerance, remove it while none of its lines is posted, or let go of a book entry it
        counts with no line; the page body re-renders with what happened."""
        token = _token(request)
        if not token:
            return _login()
        if action not in ("reopen", "write-off", "remove", "undo-entry"):
            return Response(status_code=404)
        form = await request.form()
        view, q = _view(str(form.get("view", ""))), str(form.get("q", "")).strip()
        key = str(form.get("idempotency_key"))
        bank = await api.get_bank_account(token, bank_id)
        try:
            if action == "reopen":
                await api.reopen_reconciliation(token, session_id)
            elif action == "remove":
                await api.delete_statement(token, session_id, key)
            elif action == "undo-entry":
                await api.unmatch_recon_entries(token, session_id, [str(form.get("je_id", ""))])
            else:
                data: dict = {}
                raw = str(form.get("rate", "")).strip()
                if raw:
                    try:
                        data["rate"] = api.typed_amount(raw)
                    except APIError:
                        raise  # a figure the books cannot keep: refused below naming it
                    except ValueError:
                        return await _body(token, bank, view, q, outcome=t("acct.err_bank_rate_invalid", raw=raw))
                await api.write_off_recon(token, session_id, data)
        except APIError as e:
            if e.status == 401:
                return _login()
            return await _body(token, bank, view, q, outcome=str(e.detail))
        done = {"reopen": "bank.reopened", "remove": "bank.statement_removed", "write-off": "bank.written_off",
                "undo-entry": "bank.entry_undone"}
        return await _body(token, bank, view, q, outcome=t(done[action]))

    @app.post("/accounting/reconcile/bank/{bank_id}/resolve-line")
    async def resolve_line(request: Request, bank_id: str):
        """Answer or split one line. A refusal re-renders the form with its reason and what
        was typed; a stop on entries that may already be the line's money also offers to match
        the nearest or post anyway. Success replaces the whole line."""
        token = _token(request)
        if not token:
            return _login()
        form = await request.form()
        line_id, kind = str(form.get("line_id", "")), str(form.get("form", "answer"))
        bank = await api.get_bank_account(token, bank_id)
        options, funds = await _choices(token, bank_id)
        rate = str(form.get("rate", "")).strip()
        separate = [str(j) for j in form.getlist("separate_from")]
        if kind == "split":
            codes, amounts = form.getlist("account_code"), form.getlist("amount")
            contacts = form.getlist("contact") or [""] * len(codes)
            picked = form.getlist("fund") or [""] * len(codes)
            parts = [(str(c).strip(), str(a).strip(), str(p).strip(), str(f))
                     for c, a, p, f in zip(codes, amounts, contacts, picked)]
            parts = [part for part in parts if part[0] or part[1]]

            def again(error: str, candidates: list[str] | None = None) -> FT:
                return BG.split_form(bank, options, funds, line_id=line_id, parts=parts, rate=rate, error=error,
                                     candidates=candidates)
            if not parts or not all(part[0] for part in parts):
                return again(t("reconciliation.split.account_required"))
            decision = {"kind": "post", "splits": [
                {"account_code": c, "amount": a or 0, **({"contact": p} if p else {}),
                 **({"fund_id": fund} if (fund := chosen_fund(f)) else {})}
                for c, a, p, f in parts]}
        else:
            answer, contact = str(form.get("answer", "")), str(form.get("contact", "")).strip()
            fund = str(form.get("fund", ""))

            def again(error: str, candidates: list[str] | None = None) -> FT:
                return BG.answer_form(bank, options, funds, line_id=line_id, error=error, candidates=candidates,
                                      values={"answer": answer, "contact": contact, "fund": fund, "rate": rate})
            head, _, rest = answer.partition(":")
            if head == "post" and rest:
                decision = {"kind": "post", "account_code": rest,
                            **({"fund_id": chosen} if (chosen := chosen_fund(fund)) else {})}
            elif head == "transfer" and rest:
                decision = {"kind": "transfer", "target_bank_id": rest}
            elif answer in ("cash", "suspense", "no_entry"):
                decision = {"kind": answer}
            else:
                return again(t("bank.err_choose_answer"))
            if contact:
                decision["contact"] = contact
        if separate:
            decision["separate_from"] = separate
        if rate:
            try:
                decision["rate"] = api.typed_amount(rate)
            except APIError as e:
                return again(api.error_message(e))
            except ValueError:
                return again(t("acct.err_bank_rate_invalid", raw=rate))
        if form.get("match"):  # the stop's "Match it": the nearest entry it showed, instead of what was typed
            decision = {"kind": "match", "je_ids": [str(form.get("match"))]}
        try:
            out = await api.bank_action(token, bank_id, "resolve", {
                "decisions": [{"line_ids": [line_id], **decision}],
                "idempotency_key": str(form.get("idempotency_key"))})
        except APIError as e:
            return again(str(e.detail))
        result = out["results"][0]
        if not result["ok"]:
            return again(refusal_text(result["reason"]), result.get("candidates"))
        return _line_response(await _fresh_line(token, bank, line_id), line_id)

    @app.post("/accounting/reconcile/bank/{bank_id}/ask")
    async def ask(request: Request, bank_id: str):
        token = _token(request)
        if not token:
            return _login()
        form = await request.form()
        line_id = str(form.get("line_id", ""))
        bank = await api.get_bank_account(token, bank_id)
        sent = {"line_id": line_id, "note": str(form.get("note", "")),
                "idempotency_key": str(form.get("idempotency_key"))}
        payload = {"line_ids": [line_id], "note": sent["note"], "idempotency_key": sent["idempotency_key"]}
        try:
            try:
                out = await api.bank_action(token, bank_id, "ask", payload)
            except APIError as e:
                if (e.data or {}).get("code") != api.NO_RESPONSE:
                    raise
                # An email can take longer than this page waits. The same key answers as stored.
                out = await api.bank_action(token, bank_id, "ask", payload)
            if any(r["state"] == "sending" for r in out["email"]["recipients"]):
                notice = Div(flash(out["outcome"], "info"), Button(
                    t("btn.check_again"), type="button", cls="btn btn--ghost btn--sm",
                    hx_post=bank_url(bank_id, "ask"), hx_vals=hx_vals(sent),
                    hx_target="closest [data-line]", hx_swap="outerHTML"))
            else:  # a success only when the Ask's own email state reads as sent
                notice = flash(out["outcome"], "success" if out["email"]["state"] == "sent" else "warning")
        except APIError as e:
            notice = error_flash(e)
        return _line_response(await _fresh_line(token, bank, line_id, notice), line_id)

    # ── The client's page ───────────────────────────────────────────────────

    def _question_card(q: dict, notice: FT | None = None) -> FT:
        thumbs = [A(Img(src=safe_url(a["url"]), alt="", cls="receipt-thumb"), href=safe_url(a["url"]), target="_blank", rel="noopener")
                  for a in q.get("attachments") or [] if a.get("url")]
        settled = q.get("status") != "unmatched"
        return Div(
            Div(Span(q["line_date"]), Span(q.get("bank_name") or EMPTY, cls="text-muted"),
                Span(q.get("description") or EMPTY, cls="bank-cell--text"),
                Span(f"{BG.money(q['amount'], q.get('currency'))} {q.get('currency') or ''}", cls="bank-cell--money"),
                Span(*thumbs), cls="bank-row bank-row--question"),
            P(q["note"], cls="bank-question__note") if q.get("note") else None,
            notice,
            Div(Span(t("bank.what_was_it"), cls="form-label"), Span(q.get("answer") or EMPTY),
                Span(t("bank.contact_label"), cls="form-label"), Span(q.get("contact_text") or EMPTY),
                cls="print-only"),
            None if settled else Form(
                Input(type="hidden", name="idempotency_key", value=BG.new_key()),
                Label(t("bank.what_was_it"), cls="form-label"),
                Textarea(q.get("answer") or "", name="answer", rows="2", cls="form-input", required=True),
                Label(t("bank.contact_label"), cls="form-label"),
                Input(name="contact_text", value=q.get("contact_text") or "", cls="form-input"),
                Label(t("bank.receipt"), cls="form-label"),
                Input(type="file", name="files", multiple=True, accept="image/*,.pdf", cls="form-input"),
                Div(Button(t("btn.save"), type="submit", cls="btn btn--primary"), cls="form-actions"),
                hx_post=f"/accounting/questions/{quote(q['line_id'], safe='')}/answer",
                hx_encoding="multipart/form-data", hx_target="closest [data-question]", hx_swap="outerHTML",
                cls="screen-only"),
            cls="bank-question settings-card", data_question=q["line_id"])

    @app.get("/accounting/questions")
    async def questions_page(request: Request):
        token = _token(request)
        if not token:
            return _login()
        status = request.query_params.get("status", "open")
        status = status if status in _QUESTION_STATUSES else "open"
        try:
            found = await api.bank_questions(token, status)
        except APIError as e:
            if e.status == 401:
                return _login()
            return await base_shell(page_header(t("nav.bank_questions")), no_access_banner(e),
                                    title=page_title("nav.bank_questions"), request=request)
        tabs = Nav(*[A(t(f"bank.questions_{s}"), href=f"/accounting/questions?status={s}",
                       cls="tab" + (" tab--active" if s == status else "")) for s in _QUESTION_STATUSES],
                   cls="tabs screen-only")
        items = found["items"]
        return await base_shell(
            page_header(t("nav.bank_questions"), summary=t("bank.questions_intro")),
            tabs,
            Div(*[_question_card(q) for q in items], cls="bank-questions") if items
            else P(t("bank.questions_empty"), cls="empty-state"),
            title=page_title("nav.bank_questions"), nav_active="bank_questions", request=request)

    @app.post("/accounting/questions/{line_id}/answer")
    async def answer_question(request: Request, line_id: str):
        token = _token(request)
        if not token:
            return _login()
        from celerp.ai.files import upload_content_type

        form = await request.form()
        files = [(f.filename, await f.read(), upload_content_type(f.filename, f.content_type))
                 for f in form.getlist("files") if getattr(f, "filename", "")]
        try:
            ids = (await api.bank_files(token, files))["file_ids"] if files else []
            await api.answer_bank_question(token, line_id, {
                "answer": str(form.get("answer", "")).strip(),
                "contact_text": str(form.get("contact_text", "")).strip() or None,
                "file_ids": ids, "idempotency_key": str(form.get("idempotency_key"))})
            notice = flash(t("bank.answer_saved"), "success")
        except APIError as e:
            notice = error_flash(e)
        found = await api.bank_questions(token, "all")
        q = next((i for i in found["items"] if i["line_id"] == line_id), None)
        return _question_card(q, notice) if q else notice
