# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The progress of a running import: the one element every import page shows."""

from __future__ import annotations

import math
import time

from fasthtml.common import *

from ui.i18n import t

_MEASURED_SECONDS = 4  # a speed measured over less than this is no basis for a time left


def _count(state: dict) -> str:
    """Where the import is, in words."""
    if not state["phase"]:
        return t("import.progress_starting")
    if state["phase"] == "sending":
        return t("import.progress_sending", n=f"{state['total']:,}")
    key = {"checking": "import.progress_checking", "preparing": "import.progress_preparing",
           "booking": "import.progress_booking"}.get(state["phase"], "import.progress_saving")
    return t(key, done=f"{state['done']:,}", total=f"{state['total']:,}")


def time_left(state: dict) -> str:
    """About how long the current step still takes at the speed measured so far; "" until it is known."""
    elapsed = time.time() - state["phase_started"]
    if not state["done"] or elapsed < _MEASURED_SECONDS:
        return ""
    minutes = math.ceil(round(elapsed / state["done"] * (state["total"] - state["done"]) / 60, 1))
    return t("import.progress_minutes", n=minutes) if minutes > 1 else t("import.progress_under_minute")


def _percent(state: dict) -> int:
    return state["done"] * 100 // state["total"] if state["total"] else 0


def _spoken(state: dict) -> str:
    """The step a screen reader was last told: the phase and the tenth it is in."""
    return f"{state['phase']}{_percent(state) // 10}"


def progress_bar(ref: str, state: dict, said: str | None = None) -> FT | tuple:
    """The part that renews itself. ``said`` is the step last announced: a new one is announced in
    the live line, so a screen reader is not told the same every two seconds."""
    percent, spoken = _percent(state), _spoken(state)
    bar = Div(
        P(_count(state)),
        Div(Div(cls="import-progress-fill", style=f"width:{int(percent)}%"), cls="import-progress", role="progressbar",
            aria_valuemin="0", aria_valuemax="100", aria_valuenow=str(percent), aria_label=_count(state)),
        P(time_left(state), cls="text-muted"),
        P(t("import.progress_company_busy"), cls="text-muted") if state["phase"] in ("preparing", "booking") else "",
        id="import-progress", hx_get=f"/import/progress/{ref}/bar?said={spoken}", hx_trigger="every 2s",
        hx_swap="outerHTML", hx_target="this",
    )
    if said is None or said == spoken:
        return bar
    return bar, Div(_count(state), id="import-progress-said", hx_swap_oob="innerHTML")


def stop_control(ref: str, state: dict) -> FT:
    """What the Stop area holds: the button, or that the import is stopping."""
    if state["stopping"]:
        return P(t("import.stopping"))
    return Button(t("import.stop"), type="button", cls="btn btn--secondary", hx_post=f"/import/progress/{ref}/stop",
                  hx_target="#import-progress-stop", hx_swap="innerHTML", hx_disabled_elt="this")


def progress_panel(ref: str, state: dict) -> FT:
    from ui.routes.csv_import import _step_indicator
    return Div(
        _step_indicator(4, has_mapping=True),
        progress_bar(ref, state),
        Div(_count(state), id="import-progress-said", role="status", cls="sr-only"),
        P(t("import.progress_leave")),
        Div(stop_control(ref, state), id="import-progress-stop", role="status"),
        id="import-preview",
    )
