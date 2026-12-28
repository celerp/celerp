# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Long imports: run a confirm step in the background, and serve the page that shows how far it is."""

from __future__ import annotations

import asyncio
import functools
import logging

from fasthtml.common import *
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

import ui.api_client as api
from celerp.services import import_stage
from celerp.services.background import spawn_background
from ui import import_runs
from ui.components.encode import Admitted, html_response, kept_markup, to_markup
from ui.components.import_progress import progress_bar, progress_panel, stop_control
from ui.config import REFRESH_COOKIE_NAME, get_claims, get_token
from ui.i18n import t
from ui.routes.csv_import import _company_id, import_abort_panel, import_back_link

logger = logging.getLogger(__name__)

SHOW_AFTER = 2.0  # seconds; an import finished by then answers with its result, without a bar


async def _carry_out(run: import_runs.ImportRun, handler, request: Request):
    """Run the confirm step ``handler`` as ``run`` and keep its result when the page shows it."""
    import_runs.current.set(run)
    try:
        result = await handler(request)
        # A result is a page part, or the address of the page that shows it. Any other answer (an
        # ended sign-in) is none: the kept state stays "running", which reads as cut off once the
        # run is gone.
        if run.shown and not isinstance(result, Response):
            run.keep(state="done", html=to_markup(result))
        elif run.shown and result.headers.get("HX-Redirect", "/login") != "/login":
            run.keep(state="done", goto=result.headers["HX-Redirect"])
        return result
    except Exception:
        if not run.shown:
            raise
        logger.exception("An import stopped before it finished")
    finally:
        import_runs.runs.pop(run.ref, None)


def background_import(*, home: str, base: str, title_key: str, nav_active: str):
    """Decorate the confirm step of the import under ``base``: when it takes longer than SHOW_AFTER it
    goes on in the background and the answer is its progress. A second press joins the import that is
    already running, and one after it finished shows its result."""
    page = {"home": home, "base": base, "title_key": title_key, "nav_active": nav_active}

    def decorate(handler):
        @functools.wraps(handler)
        async def confirm(request: Request):
            token = get_token(request)
            ref = str((await request.form()).get("csv_ref") or "")
            if not token or import_stage.stage_paths(ref) is None:
                return await handler(request)
            company_id, user = await _company_id(token), str(get_claims(request).get("sub") or "")
            run = import_runs.runs.get(ref)
            if run is not None and (run.company_id, run.user) != (company_id, user):
                return import_abort_panel(message=t("import.csv_expired"), import_more_href=base, back_href=home,
                                          has_mapping=True)
            if run is None:
                if import_stage.read_stage(company_id, ref) is None:
                    kept = import_stage.read_progress(company_id, ref)
                    if kept and kept["user"] == user and kept["state"] == "done":
                        return _go(kept["goto"]) if kept["goto"] else html_response(kept_markup(kept["html"]))
                run = import_runs.ImportRun(ref=ref, company_id=company_id, user=user, page=page, first_token=token,
                                            token=token, refresh_token=request.cookies.get(REFRESH_COOKIE_NAME) or "")
                import_runs.runs[ref] = run
                run.task = spawn_background(_carry_out(run, handler, request))
            if not run.shown:
                await asyncio.wait({run.task}, timeout=SHOW_AFTER)
                if run.task.done() and not run.shown:
                    return run.task.result()
            run.shown = True
            run.keep()
            return html_response(progress_panel(ref, run.state()),
                                 headers={"HX-Push-Url": f"/import/progress/{ref}"})
        return confirm
    return decorate


def _go(address: str) -> Response:
    return Response("", headers={"HX-Redirect": address})


async def _state(request: Request, token: str, ref: str) -> dict | None:
    """The state of the import ``ref`` when the caller started it in the company they work in."""
    company_id = await _company_id(token)
    run = import_runs.runs.get(ref)
    if run is not None:
        state = run.state() if run.company_id == company_id else None
    else:
        state = import_stage.read_progress(company_id, ref)
        if state and state["state"] == "running":
            state["state"] = "interrupted"
    return state if state and state["user"] == str(get_claims(request).get("sub") or "") else None


def _ended_panel(state: dict) -> Admitted:
    """The kept result of a finished import, or how far one that was cut off had come."""
    if state["state"] == "done":
        return kept_markup(state["html"])
    message = (t("import.interrupted", done=f"{state['done']:,}", total=f"{state['total']:,}")
               if state["phase"] == "saving" else t("import.interrupted_early") if state["phase"] == "checking"
               else t("import.interrupted_unknown"))
    return to_markup(import_abort_panel(message=message, import_more_href=state["base"], back_href=state["home"],
                                        has_mapping=True))


def setup_routes(app):

    @app.get("/import/progress/{ref}")
    async def import_progress_page(request: Request, ref: str):
        from ui.components.shell import base_shell, page_header, page_title
        token = get_token(request)
        if not token:
            return RedirectResponse("/login", status_code=302)
        state = await _state(request, token, ref)
        if state is None:
            raise api.APIError(404, t("error.page_not_found_body"))
        if state["goto"]:
            return RedirectResponse(state["goto"], status_code=302)
        return await base_shell(
            page_header(t(state["title_key"]), import_back_link(state["home"])),
            progress_panel(ref, state) if state["state"] == "running" else _ended_panel(state),
            title=page_title(state["title_key"]), nav_active=state["nav_active"], request=request,
        )

    @app.post("/import/progress/{ref}/stop")
    async def import_progress_stop(request: Request, ref: str):
        """Stop the import after the records being saved now. One that saves all its records in one
        step has nothing to stop at: the answer says so."""
        token = get_token(request)
        if not token:
            return _go("/login")
        try:
            state = await _state(request, token, ref)
        except api.APIError as e:
            api.raise_if_signed_out(e)
            return api.refusal_response(e)
        run = import_runs.runs.get(ref)
        if state is None or run is None:
            return _go(f"/import/progress/{ref}")
        if run.phase == "sending" and not run.stopping:
            return P(t("import.no_stop"))
        run.stopping = True
        return stop_control(ref, run.state())

    @app.get("/import/progress/{ref}/bar")
    async def import_progress_bar(request: Request, ref: str, said: str = ""):
        token = get_token(request)
        if not token:
            return _go("/login")
        try:
            state = await _state(request, token, ref)
        except api.APIError as e:
            api.raise_if_signed_out(e)
            return Response(status_code=204)  # busy with the import: the bar stays and asks again
        if state is None:
            return _go(f"/import/progress/{ref}")
        if state["state"] == "running":
            return progress_bar(ref, state, said)
        if state["goto"]:
            return _go(state["goto"])
        return html_response(_ended_panel(state),
                             headers={"HX-Retarget": "#import-preview", "HX-Reswap": "outerHTML"})
