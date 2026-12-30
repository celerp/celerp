# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Settings - Web Access: a connection's first sync.

Connecting never syncs. The connection's one next step is this preview: what the first
sync would do in the directions chosen, read from both sides without writing to either,
then an explicit Start. After it runs, the connector page shows what it did and how to
undo it.
"""
from __future__ import annotations

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ui.components.activity import fmt_price, fmt_qty, relative_time
from ui.i18n import get_lang, refusal_text, t
from ui.components.encode import html_response


# The preview's tables, in the order its tabs show them.
_SHOW = ("matches", "new", "no-sku", "problems", "publish", "orders")
_SHOW_KEY = {"matches": "matches", "new": "new", "no-sku": "no_sku", "problems": "problems",
             "publish": "to_publish", "orders": "orders"}


def get_connector(platform: str):
    from ui.routes.settings_connectors import get_connector as connector
    return connector(platform)


def _cell(value) -> str:
    from ui.routes.settings_connectors import _cell as cell
    return cell(value)


def _when(value) -> str:
    return relative_time(value) if value else "--"


def _preview_url(platform: str, show: str, orders_from: str) -> str:
    from urllib.parse import urlencode

    params = {"show": show, **({"orders_from": orders_from} if orders_from else {})}
    return f"/settings/connectors/{platform}/first-sync?{urlencode(params)}"


def _table(headers: list[tuple[str, bool]], rows: list[list], lang: str) -> FT:
    """A data table; a numeric column's header sits right, over its figures."""
    if not rows:
        return P(t("connectors.preview_none", lang), cls="empty-state-msg")
    def number(numeric: bool) -> dict:
        return {"cls": "cell--number"} if numeric else {}

    return Table(
        Thead(Tr(*[Th(label, **number(numeric)) for label, numeric in headers])),
        Tbody(*[Tr(*[Td(value, **number(numeric)) for value, (_, numeric) in zip(row, headers)],
                   cls="data-row") for row in rows]),
        cls="data-table",
    )


def _value(field: str, value) -> str:
    """A compared field's value; a price through the price formatter."""
    return fmt_price(value, field) if field.endswith("price") and value is not None else _cell(value)


def _differences(differences: dict, lang: str) -> str:
    if not differences:
        return "--"
    return "; ".join(
        t("connectors.preview_difference" if both[1] is not None else "connectors.preview_difference_uncompared", lang,
          field=t("file_tag.product_images" if key == "images" else f"connectors.conflict_field_{key}", lang),
          celerp=_value(key, both[0]), remote=_value(key, both[1]))
        for key, both in differences.items()
    )


def _stock(row: dict, lang: str) -> str:
    """A match's store stock, and the count the first sync gives it when that differs; both
    counts for a product that sends nothing until a person turns it on."""
    change = row.get("stock_change")
    if not change:
        return "--" if row.get("stock") is None else fmt_qty(row["stock"])
    store, ours = fmt_qty(change["store"]), fmt_qty(change["celerp"])
    if row.get("sends_stock"):
        return f"{store} \u2192 {ours}"
    return t("connectors.preview_difference", lang, field=t("connectors.preview_stock", lang),
             celerp=ours, remote=store)


def _section(platform: str, preview: dict, show: str, lang: str) -> FT:
    service = get_connector(platform).display_name
    products_in = preview.get("new_created")
    sending = sum(bool(r.get("sends_stock")) for r in preview.get(show) or ()) if show in ("matches", "new") else 0
    if show == "matches":
        hint = t("connectors.preview_matches_hint", lang, service=service)
        table = _table(
            [(t("connectors.preview_sku", lang), False), (t("connectors.preview_celerp_name", lang), False),
             (t("connectors.preview_store_name", lang, service=service), False),
             (t("connectors.preview_differences", lang), False),
             (t("connectors.preview_stock", lang), True),
             (t("connectors.preview_changed", lang, service=service), False)],
            [[_cell(r.get("sku")), _cell(r.get("celerp_name")), _cell(r.get("name")),
              _differences(r.get("differences") or {}, lang), _stock(r, lang), _when(r.get("modified"))]
             for r in preview["matches"]], lang)
        if preview.get("stock_changes"):
            hint = Span(hint, " ", t("connectors.preview_stock_changes", lang, n=preview["stock_changes"],
                                     service=service))
    elif show == "new":
        hint = t("connectors.preview_new_created" if products_in else "connectors.preview_new_left",
                 lang, service=service)
        table = _table(
            [(t("connectors.preview_sku", lang), False), (t("connectors.preview_store_name", lang, service=service), False),
             (t("connectors.preview_price", lang), True), (t("connectors.preview_changed", lang, service=service), False)],
            [[_cell(r.get("sku")), _cell(r.get("name")), _cell(fmt_price(r.get("price"), "sale_price")),
              _when(r.get("modified"))] for r in preview["new"]], lang)
    elif show == "no-sku":
        hint = t("connectors.attention_no_sku", lang, service=service)
        table = _table(
            [(t("connectors.preview_store_name", lang, service=service), False),
             (t("connectors.preview_changed", lang, service=service), False)],
            [[_cell(r.get("name")), _when(r.get("modified"))] for r in preview["no_sku"]], lang)
    elif show == "problems":
        hint = t("connectors.preview_problems_hint", lang)
        table = _table(
            [(t("connectors.preview_sku", lang), False), (t("connectors.preview_store_name", lang, service=service), False),
             (t("connectors.preview_reason", lang), False)],
            [[_cell(r.get("sku")), _cell(r.get("name")), _cell(refusal_text(r.get("reason")))]
             for r in preview["problems"]], lang)
    elif show == "publish":
        hint = t("connectors.preview_publish_hint", lang, service=service)
        table = _table(
            [(t("connectors.preview_sku", lang), False), (t("connectors.preview_celerp_name", lang), False),
             (t("connectors.preview_celerp_changed", lang), False)],
            [[_cell(r.get("sku")), _cell(r.get("name")), _when(r.get("modified"))]
             for r in preview["to_publish"]], lang)
    else:
        hint = ""  # the accounting effect stands above the tabs
        table = _table(
            [(t("connectors.preview_order", lang), False), (t("connectors.status", lang), False),
             (t("connectors.preview_placed", lang), False), (t("connectors.preview_total", lang), True),
             (t("connectors.preview_effect", lang), False)],
            [[_cell(r.get("number")), _cell(t(r["status_key"], lang) if r.get("status_key") else r.get("status")),
              _when(r.get("created")),
              _cell(fmt_price(r.get("total"), None, r.get("currency"))),
              t("connectors.preview_issued", lang) if r.get("posts") else t("connectors.preview_recorded", lang)]
             for r in preview["orders"]], lang)
    if sending:
        hint = Span(hint, " ", t("connectors.preview_stock_sends", lang, n=sending, service=service))
    return Div(P(hint, cls="settings-hint") if hint else Span(), table, cls="first-sync-section")


def _tab_label(platform: str, show: str, n: int, lang: str) -> str:
    from celerp.connectors.base import entity_flow_label, flow_of

    if show == "orders":
        kind = entity_flow_label(flow_of(get_connector(platform), "orders"), lang)
        return t("connectors.preview_tab_orders", lang, kind=kind, n=n)
    return t(f"connectors.preview_tab_{show.replace('-', '_')}", lang, n=n)


def _preview_body(platform: str, preview: dict, show: str, orders_from: str, lang: str) -> FT:
    """The import-from day with any notice on it, the preview's counts as tabs, the table
    the URL names, and each record on that is counted only when it runs. Every part is
    the preview's (build_preview); the page decides nothing from the directions."""
    from celerp.connectors.base import entity_flow_label

    tabs = [s for s in _SHOW if _SHOW_KEY[s] in preview.get("tables", ())]
    uncounted = preview.get("uncounted", ())
    sent = preview.get("sent", ())
    if show not in tabs:
        show = next((s for s in tabs if preview[_SHOW_KEY[s]]), tabs[0] if tabs else "")
    nav = Div(*[
        A(_tab_label(platform, s, len(preview[_SHOW_KEY[s]]), lang),
          href=_preview_url(platform, s, orders_from),
          cls=f"tab {'tab--active' if s == show else ''}")
        for s in tabs
    ], cls="settings-tabs")
    dated = Form(
        Label(t("connectors.preview_orders_from", lang), For="first-sync-orders-from"),
        Input(type="date", name="orders_from", id="first-sync-orders-from", value=orders_from, cls="input input--sm"),
        Input(type="hidden", name="show", value=show),
        Button(t("connectors.preview_apply", lang), type="submit", cls="btn btn--sm btn--outline"),
        P(t("connectors.preview_orders_from_hint", lang), cls="settings-hint"),
        method="get", action=f"/settings/connectors/{platform}/first-sync", cls="first-sync-date",
    )
    return Div(
        # The receipt Start hands back: refreshed with the preview, so Start always names
        # the version on the page.
        Input(type="hidden", name="preview_version", value=preview.get("version") or "",
              id=f"first-sync-preview-version-{platform}"),
        dated,
        P(preview["start_notice"], cls="flash flash--info") if preview.get("start_notice") else Span(),
        P(preview["order_effect"], cls="flash flash--info") if preview.get("order_effect") else Span(),
        _left_out(platform, preview.get("unread") or [], lang),
        *[P(t("connectors.preview_uncounted", lang, kind=entity_flow_label(key, lang)), cls="settings-hint")
          for key in uncounted],
        *[P(t("connectors.preview_sends_only", lang, kind=entity_flow_label(key, lang)), cls="settings-hint")
          for key in sent],
        nav,
        _section(platform, preview, show, lang) if show else Span() if uncounted or sent
        else P(t("connectors.preview_nothing", lang)),
        _match_choice(platform, preview, lang),
        id=f"first-sync-preview-{platform}",
        hx_get=_preview_url(platform, show, orders_from) + "&fragment=1",
        hx_trigger="connectorDirectionsChanged from:body",
        hx_swap="outerHTML",
    )


def _preview_loading(platform: str, show: str, orders_from: str, lang: str) -> FT:
    """The preview's place while the store is read: it fetches the preview by itself."""
    return Div(
        P(Span(cls="btn-spinner"), " ",
          t("connectors.preview_reading", lang, service=get_connector(platform).display_name),
          cls="settings-hint", aria_busy="true"),
        id=f"first-sync-preview-{platform}",
        hx_get=_preview_url(platform, show, orders_from) + "&fragment=1",
        hx_trigger="load",
        hx_swap="outerHTML",
    )


def _start_slot(platform: str, form: FT | None = None, **attrs) -> FT:
    """Where the Start form sits; it comes with the preview it starts."""
    return Div(form or "", id=f"first-sync-start-{platform}", **attrs)


def _left_out(platform: str, unread: list[dict], lang: str) -> FT:
    """The records the tables leave out, each named with its reason and what to do; apart from
    them those the platform gave no answer for."""
    from celerp.connectors.upsert import UNANSWERED

    def group(key: str, rows: list[dict]) -> FT:
        return Details(
            Summary(t(key, lang, service=get_connector(platform).display_name, n=len(rows))),
            Ul(*[Li(Strong(r["label"]), ": ", refusal_text(r["reason"])) for r in rows]),
            open=len(rows) <= 10, cls="flash flash--warning",
        ) if rows else Span()

    return Div(group("connectors.preview_unread", [r for r in unread if r["kind"] != UNANSWERED]),
               group("connectors.preview_unanswered", [r for r in unread if r["kind"] == UNANSWERED]))


def _match_choice(platform: str, preview: dict, lang: str) -> FT:
    """How products found on both sides link; only when the first sync links products.
    It sits in the preview, so a direction change refreshes it with the tables."""
    if "matches" not in preview.get("tables", ()):
        return Span()
    service = get_connector(platform).display_name
    return Div(
        P(t("connectors.preview_match_title", lang), cls="settings-section-title"),
        Label(Input(type="radio", name="match", value="keep", checked=True), " ",
              t("connectors.preview_match_keep", lang, service=service)),
        Label(Input(type="radio", name="match", value="take"), " ",
              t("connectors.preview_match_take", lang, service=service)),
        cls="first-sync-match",
    )


def _start_form(platform: str, orders_from: str, lang: str) -> FT:
    service = get_connector(platform).display_name
    return Form(
        Input(type="hidden", name="orders_from", value=orders_from),
        P(t("connectors.preview_start_hint", lang, service=service), cls="settings-hint"),
        Div(
            Button(Span(t("connectors.start_first_sync", lang)), Span(cls="btn-spinner"),
                   type="submit", cls="btn btn--primary", hx_disabled_elt="this"),
            A(t("btn.cancel", lang), href=f"/settings/connectors/{platform}", cls="btn btn--outline"),
            cls="connector-action-area",
        ),
        Div(id=f"first-sync-start-result-{platform}"),
        hx_post=f"/settings/connectors/{platform}/first-sync",
        hx_target=f"#first-sync-start-result-{platform}",
        hx_include=f"#first-sync-preview-version-{platform}, #first-sync-preview-{platform} [name=match]",
        cls="settings-card first-sync-start",
    )


def first_sync_summary_card(platform: str, summary: dict, lang: str, error: str | None = None) -> FT:
    """What the first sync did and the ways back: Import History undoes the products it
    created with their opening stock; Undo links detaches the products it linked and
    brings back values it took from the store; each imported invoice is voided on its
    own, which keeps its audit trail (posted accounting is never deleted). A first sync
    that stopped shows the reason and a way to run it again; one waiting to be tried
    again by itself shows the reason and a way to try it now, as do changes waiting to be
    sent to the store."""
    service = get_connector(platform).display_name
    outbound = _outbound_waiting(platform, summary.get("outbound") or {}, service, lang)
    if not summary.get("started_at"):
        if outbound:
            return Div(outbound, Span(error, cls="flash flash--warning") if error else Span(),
                       id=f"first-sync-summary-{platform}", cls="settings-card")
        return Span(error, cls="flash flash--warning") if error else Span()
    batch = summary.get("batch")
    links = summary.get("links") or []
    undone = all(link.get("outcome") for link in links)
    invoices = summary.get("invoices") or []
    stopped = None
    if summary.get("state") == "failed":
        stopped = "connectors.first_sync_failed"
    elif summary.get("state") in ("starting", "running") and summary.get("next_attempt_at"):
        stopped = "connectors.first_sync_waiting"
    return Div(
        P(t("connectors.first_sync_title", lang), cls="settings-section-title"),
        P(t("connectors.first_sync_started", lang, when=_when(summary["started_at"]))),
        Div(
            P(t(stopped, lang, reason=_failure_reason(summary.get("error"), service, lang))),
            Button(t("connectors.first_sync_retry", lang), cls="btn btn--sm btn--primary",
                   hx_post=f"/settings/connectors/{platform}/first-sync/retry",
                   hx_target=f"#first-sync-summary-{platform}", hx_swap="outerHTML"),
            cls="flash flash--warning",
        ) if stopped else Span(),
        outbound or Span(),
        P(t("connectors.first_sync_created", lang, n=batch["rows"]), " ",
          A(t("connectors.first_sync_import_history", lang), href="/settings/inventory?tab=import-history"))
        if batch else Span(),
        Div(
            P(t("connectors.first_sync_links_undone" if undone else "connectors.first_sync_links",
                lang, n=len(links), service=service)),
            *([] if undone else [Button(
                t("connectors.first_sync_undo_links", lang), cls="btn btn--sm btn--outline",
                hx_post=f"/settings/connectors/{platform}/first-sync/undo-links",
                hx_target=f"#first-sync-summary-{platform}", hx_swap="outerHTML",
                hx_confirm=t("connectors.first_sync_undo_links_confirm", lang, n=len(links), service=service),
            )]),
            _kept_links(links, service, lang),
        ) if links else Span(),
        Div(
            P(t("connectors.first_sync_invoices", lang, n=len(invoices))),
            Table(
                Thead(Tr(Th(t("connectors.preview_order", lang)), Th(t("connectors.status", lang)),
                         Th(t("connectors.preview_total", lang), cls="cell--number"))),
                Tbody(*[Tr(Td(A(_cell(i.get("number")), href=f"/docs/{i['entity_id']}")),
                           Td(_cell(i.get("status"))),
                           Td(_cell(fmt_price(i.get("total"))), cls="cell--number"), cls="data-row")
                        for i in invoices]),
                cls="data-table",
            ),
        ) if invoices else Span(),
        Span(error, cls="flash flash--warning") if error else Span(),
        id=f"first-sync-summary-{platform}",
        cls="settings-card",
    )


def _outbound_waiting(platform: str, outbound: dict, service: str, lang: str) -> FT | None:
    """How many changes wait to be sent to the store and why, with Retry to try them now;
    None when nothing waits."""
    from ui.routes.settings_connectors import sync_failure_reason

    if not outbound.get("waiting"):
        return None
    return Div(
        P(t("connectors.outbound_waiting", lang, service=service, n=outbound["waiting"],
            reason=sync_failure_reason(outbound.get("reason"), service, lang))),
        Button(t("connectors.outbound_retry", lang), cls="btn btn--sm btn--primary",
               hx_post=f"/settings/connectors/{platform}/outbound/retry",
               hx_target=f"#first-sync-summary-{platform}", hx_swap="outerHTML"),
        cls="flash flash--warning",
    )


# The link record keeps the price under both item keys; both read as the price.
_LINK_FIELD_LABEL = {"retail_price": "sale_price"}


def _kept_links(links: list[dict], service: str, lang: str) -> FT:
    """The items an undo of the links left as they are, each with why: linked to another
    product since, no longer in Celerp, or a value or file changed since the first sync
    (both values shown, so the person can set the earlier one back on the item)."""
    rows = []
    for link in links:
        outcome = link.get("outcome")
        if outcome is None or (outcome == "undone" and not link.get("fields") and not link.get("kept_files")):
            continue
        reasons = []
        if outcome in ("relinked", "gone"):
            reasons.append(t(f"connectors.first_sync_link_{outcome}", lang, service=service))
        labels: dict[str, str] = {}
        for key, both in (link.get("fields") or {}).items():
            label = t(f"connectors.conflict_field_{_LINK_FIELD_LABEL.get(key, key)}", lang)
            labels.setdefault(label, t("connectors.first_sync_link_kept_field", lang, field=label,
                                       current=_cell(both.get("current")), before=_cell(both.get("before"))))
        reasons.extend(labels.values())
        if link.get("kept_files"):
            reasons.append(t("connectors.first_sync_link_kept_files", lang, n=len(link["kept_files"])))
        item = " ".join(str(v) for v in (link.get("sku"), link.get("name")) if v) or "--"
        rows.append(Li(A(item, href=f"/inventory/{link['entity_id']}") if outcome != "gone" else item,
                       ": ", "; ".join(reasons)))
    if not rows:
        return Span()
    return Div(P(t("connectors.first_sync_links_kept", lang)), Ul(*rows))


def _failure_reason(error: dict | None, service: str, lang: str) -> str:
    """A stopped first sync's reason: a locale key, or what it stored in plain words
    (sync_failure_reason)."""
    from ui.routes.settings_connectors import sync_failure_reason

    error = error or {}
    return t(error["key"], lang) if error.get("key") else sync_failure_reason(error.get("detail"), service, lang)


def setup_first_sync_routes(app) -> None:
    from ui.routes import settings_connectors as sc
    from ui.routes.settings import _check_permission, _token

    async def _guard(request: Request, platform: str):
        token = _token(request)
        if not token:
            return None, Span(t("error.session_expired"), cls="flash flash--warning")
        if (r := await _check_permission(request, "manage_integrations")):
            return None, r
        if (err := sc._validate_platform(platform)):
            return None, err
        return token, None

    @app.get("/settings/connectors/{platform}/first-sync")
    async def first_sync_preview(request: Request, platform: str):
        """The first sync's preview: counts and tables for the chosen directions,
        the import-from day, how matching products link, and Start."""
        token = _token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        if (r := await _check_permission(request, "manage_integrations")):
            return r
        if sc._validate_platform(platform) is not None:
            return RedirectResponse("/settings/cloud?tab=website", status_code=302)
        from ui.api_client import APIError, get_first_sync_preview
        from ui.components.shell import base_shell, page_header
        from ui.components.table import breadcrumbs

        lang = get_lang(request)
        company_id = sc._request_company_id(request)
        config = await sc._get_connector_config(company_id, platform)
        if config is None or config.first_sync_state != "pending":
            return RedirectResponse(f"/settings/connectors/{platform}", status_code=302)
        show = request.query_params.get("show", "")
        orders_from = request.query_params.get("orders_from", "")
        if request.query_params.get("fragment"):
            try:
                preview = await get_first_sync_preview(token, platform, orders_from or None)
            except APIError as exc:
                return (
                    Div(Span(refusal_text(exc.detail) or str(exc.detail), cls="flash flash--warning"), " ",
                        A(t("btn.try_again", lang), href=_preview_url(platform, show, orders_from),
                          cls="btn btn--sm btn--outline"),
                        id=f"first-sync-preview-{platform}"),
                    _start_slot(platform, hx_swap_oob="true"),
                )
            start_date = str(preview["orders_from"])[:10]
            return (_preview_body(platform, preview, show, start_date, lang),
                    _start_slot(platform, _start_form(platform, start_date, lang), hx_swap_oob="true"))
        service = get_connector(platform).display_name
        tab = get_connector(platform).category.value
        return await base_shell(
            breadcrumbs([(t("settings_cloud.web_access", lang), f"/settings/cloud?tab={tab}"),
                         (service, f"/settings/connectors/{platform}"),
                         (t("connectors.review_first_sync", lang), None)]),
            page_header(t("connectors.preview_title", lang, service=service),
                        A(t("connectors.back_to_connectors", lang), href=f"/settings/connectors/{platform}",
                              cls="btn btn--secondary btn--sm")),
            P(t("connectors.preview_intro", lang, service=service), cls="settings-hint"),
            Div(sc._entity_direction_rows(platform, config.entity_directions, lang, detail=True),
                cls="settings-card"),
            Div(_preview_loading(platform, show, orders_from, lang), cls="settings-card"),
            _start_slot(platform),
            title=f"{t('connectors.review_first_sync', lang)} - {service}",
            nav_active="settings",
            request=request,
        )

    @app.post("/settings/connectors/{platform}/first-sync")
    async def first_sync_start(request: Request, platform: str):
        """Start the first sync with the choices on the preview, then go to the
        connector's page, where it shows its progress."""
        token, refused = await _guard(request, platform)
        if refused is not None:
            return refused
        from ui.api_client import APIError, start_first_sync

        lang = get_lang(request)
        form = await request.form()
        config = await sc._get_connector_config(sc._request_company_id(request), platform)
        try:
            await start_first_sync(token, platform, dict(config.entity_directions if config else {}),
                                   str(form.get("match") or "keep"), str(form.get("orders_from") or "") or None,
                                   str(form.get("preview_version") or ""))
        except APIError as exc:
            # The preview is read again with the refusal, so a preview that changed shows
            # its new version, to review and start again.
            return html_response(Span(refusal_text(exc.detail) or str(exc.detail), cls="flash flash--warning"), headers={"HX-Trigger": "connectorDirectionsChanged"})
        return Response(status_code=204, headers={"HX-Redirect": f"/settings/connectors/{platform}"})

    @app.post("/settings/connectors/{platform}/first-sync/retry")
    async def first_sync_retry(request: Request, platform: str):
        """Start a stopped first sync again, then show the summary."""
        token, refused = await _guard(request, platform)
        if refused is not None:
            return refused
        from ui.api_client import APIError, get_first_sync_summary, retry_first_sync

        lang = get_lang(request)
        error = None
        try:
            await retry_first_sync(token, platform)
        except APIError as exc:
            error = refusal_text(exc.detail) or str(exc.detail)
        return first_sync_summary_card(platform, await get_first_sync_summary(token, platform), lang, error)

    @app.post("/settings/connectors/{platform}/outbound/retry")
    async def outbound_retry(request: Request, platform: str):
        """Try the changes waiting to be sent to the store now, then show the summary."""
        token, refused = await _guard(request, platform)
        if refused is not None:
            return refused
        from ui.api_client import APIError, get_first_sync_summary, retry_outbound

        lang = get_lang(request)
        error = None
        try:
            await retry_outbound(token, platform)
        except APIError as exc:
            error = refusal_text(exc.detail) or str(exc.detail)
        return first_sync_summary_card(platform, await get_first_sync_summary(token, platform), lang, error)

    @app.post("/settings/connectors/{platform}/first-sync/undo-links")
    async def first_sync_undo_links(request: Request, platform: str):
        """Undo the links the first sync made, then show the summary again."""
        token, refused = await _guard(request, platform)
        if refused is not None:
            return refused
        from ui.api_client import APIError, get_first_sync_summary, undo_first_sync_links

        lang = get_lang(request)
        error = None
        try:
            await undo_first_sync_links(token, platform)
        except APIError as exc:
            error = refusal_text(exc.detail) or str(exc.detail)
        return first_sync_summary_card(platform, await get_first_sync_summary(token, platform), lang, error)
