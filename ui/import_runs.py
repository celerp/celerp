# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Imports that go on in the background of this UI process while their page shows how far they are.

A run lives in ``runs`` while it is alive. Once its progress page is in use, its state is also
kept beside the staged file (import_stage.write_progress), so the result is there after the page
was left, and a file that says "running" without a live run is an import that was cut off."""

from __future__ import annotations

import asyncio
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass, field

from celerp.services import import_stage

logger = logging.getLogger(__name__)


@dataclass
class ImportRun:
    ref: str
    company_id: str
    user: str
    page: dict  # home, base, title_key and nav_active of the import's pages
    first_token: str
    token: str
    refresh_token: str
    phase: str = ""  # "checking", "saving", "preparing" and "booking" (counted, then saved together) or "sending" (saved together, no count); "" until one is reported
    done: int = 0
    total: int = 0
    phase_started: float = field(default_factory=time.time)
    shown: bool = False
    stopping: bool = False  # the person pressed Stop
    task: asyncio.Task | None = field(default=None, repr=False)

    def state(self) -> dict:
        return {"state": "running", "phase": self.phase, "done": self.done, "total": self.total,
                "phase_started": self.phase_started, "user": self.user, "html": "", "goto": "", "stopping": self.stopping, **self.page}

    def keep(self, **changes) -> None:
        """Keep the state on disk once the progress page is in use; a shorter import leaves nothing."""
        if not self.shown:
            return
        try:
            import_stage.write_progress(self.ref, {**self.state(), **changes})
        except OSError:
            logger.warning("Could not keep the progress of an import", exc_info=True)  # the import goes on


runs: dict[str, ImportRun] = {}
current: ContextVar[ImportRun | None] = ContextVar("celerp_import_run", default=None)


def report(phase: str, done: int, total: int) -> None:
    """Tell the import running in this context, if any, that ``done`` of ``total`` records of
    ``phase`` have been answered."""
    run = current.get()
    if run is None:
        return
    if phase != run.phase:
        run.phase, run.phase_started = phase, time.time()
    run.done, run.total = done, total
    # Only saving changes the books, so only its counts have to outlive this process.
    if phase == "saving" or done == 0:
        run.keep()


def stopping() -> bool:
    """Whether the import running in this context, if any, was asked to stop."""
    run = current.get()
    return run is not None and run.stopping


async def live_token(token: str) -> str:
    """The token to send a request with. An import can outlast the sign-in it was started with, so
    the running import's token is renewed once it is past half its life."""
    run = current.get()
    if run is None or token != run.first_token:
        return token
    from ui import api_client, config
    if run.refresh_token and config.token_needs_refresh(run.token):
        try:
            run.token, run.refresh_token = await api_client.refresh_access_token(run.refresh_token)
        except api_client.APIError as e:
            if e.status == 401:
                raise
            # Any other failure says nothing about the sign-in: the token it has is still used.
    return run.token
