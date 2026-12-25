# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Country pack fields on a contact or document page: one click-to-edit row per field the
pack declares for the entity, saved in the entity's ``attributes``, with the country check's
message under a value that breaks its rule (the value saves either way).

``pack_fields_card`` renders the card; ``add_pack_field_routes`` adds the edit, display and
save routes under a page's base URL from the page's own read and save calls.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable

from fasthtml.common import FT, H3, Div, P, Table, Td, Tr
from starlette.requests import Request

from celerp.services.field_schema import effective_field_schema
from celerp.services.permissions import role_has_permission
from ui.api_client import APIError, get_company, raise_if_signed_out
from ui.components.encode import html_response
from ui.components.shell import toast_header
from ui.components.table import EMPTY, editable_cell
from ui.i18n import t

# read(request, token, entity_id) -> (attributes, field messages, company settings, read only)
Read = Callable[[Request, str, str], Awaitable[tuple[dict, dict, dict, bool]]]
# save(token, entity_id, edited_from, attributes) -> the API's reply; refused while the entity no
# longer holds ``edited_from``, the attributes the edit was made on
Save = Callable[[str, str, dict, dict], Awaitable[dict]]


def pack_field_cell(base_url: str, key: str, value, message: str | None, *, read_only: bool = False) -> FT:
    """One pack field value with the country check's message under it."""
    shown = (str(value) if value not in (None, "") else EMPTY, *([Div(message, cls="form-hint")] if message else []))
    if read_only:
        return Td(*shown)
    return Td(*shown, title=t("documents.click_to_edit"), hx_get=f"{base_url}/pack-fields/{key}/edit",
              hx_target="this", hx_swap="outerHTML", hx_trigger="click", cls="cell cell--clickable")


def pack_fields_card(base_url: str, entity: str, settings: dict, attributes: dict | None, messages: dict | None,
                     *, read_only: bool = False) -> FT | str:
    """The card of the country pack's ``entity`` fields; nothing when the pack declares none."""
    fields = effective_field_schema(settings, entity=entity)
    if not fields:
        return ""
    attributes, messages = attributes or {}, messages or {}
    return Div(
        H3(t("pack_field.section_title"), cls="section-title"),
        Table(*[Tr(Td(f["label"], cls="detail-label"),
                   pack_field_cell(base_url, f["key"], attributes.get(f["key"]), messages.get(f["key"]),
                                   read_only=read_only))
                for f in fields], cls="detail-table"),
        cls="detail-card section-card",
    )


def pack_fields_state(get: Callable[[str, str], Awaitable[dict]], permission: str, role_of: Callable[[Request], str]) -> Read:
    """The ``read`` of a page's pack field routes: the record ``get`` returns with its attributes
    and field messages, the company's settings, and whether the signed-in role lacks ``permission``."""
    async def read(request: Request, token: str, entity_id: str) -> tuple[dict, dict, dict, bool]:
        record = await get(token, entity_id)
        settings = (await get_company(token)).get("settings") or {}
        return (record.get("attributes") or {}, record.get("field_messages") or {}, settings,
                not role_has_permission(settings, role_of(request), permission))
    return read


def add_pack_field_routes(app, base: str, entity: str, read: Read, save: Save, token_of: Callable[[Request], str | None]) -> None:
    """Edit, display and save routes for the pack field cells under ``base`` (a path with an
    ``{entity_id}`` parameter), reading and saving through the page's own calls."""

    def _field(settings: dict, key: str) -> dict | None:
        return next((f for f in effective_field_schema(settings, entity=entity) if f["key"] == key), None)

    async def _display(request: Request, entity_id: str, key: str, refused: str | None = None):
        token = token_of(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            attributes, messages, _settings, read_only = await read(request, token, entity_id)
        except APIError as e:
            raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        cell = pack_field_cell(base.format(entity_id=entity_id), key, attributes.get(key), messages.get(key),
                               read_only=read_only)
        return html_response(cell, headers=toast_header(refused, "error")) if refused else cell

    @app.get(f"{base}/pack-fields/{{key}}/display")
    async def pack_field_display(request: Request, entity_id: str, key: str):
        return await _display(request, entity_id, key)

    @app.get(f"{base}/pack-fields/{{key}}/edit")
    async def pack_field_edit(request: Request, entity_id: str, key: str):
        token = token_of(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        try:
            attributes, _messages, settings, read_only = await read(request, token, entity_id)
        except APIError as e:
            raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        field = _field(settings, key)
        if field is None or read_only:
            return P(t("label.not_editable"), cls="cell-error")
        url = f"{base.format(entity_id=entity_id)}/pack-fields/{key}"
        return editable_cell(entity_id, key, attributes.get(key), patch_url=url, aria_label=field["label"])

    @app.patch(f"{base}/pack-fields/{{key}}")
    async def pack_field_patch(request: Request, entity_id: str, key: str):
        token = token_of(request)
        if not token:
            return P(t("error.session_expired"), cls="cell-error")
        value = str((await request.form()).get("value", "")).strip()
        try:
            attributes, _messages, settings, _read_only = await read(request, token, entity_id)
        except APIError as e:
            raise_if_signed_out(e)
            return P(str(e.detail), cls="cell-error")
        if _field(settings, key) is None:
            return P(t("label.not_editable"), cls="cell-error")
        try:
            await save(token, entity_id, attributes, {**attributes, key: value})
        except APIError as e:
            raise_if_signed_out(e)
            return await _display(request, entity_id, key, refused=str(e.detail))
        return await _display(request, entity_id, key)
