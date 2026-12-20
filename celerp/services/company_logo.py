# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The company's own logo, shown beside the Celerp logo in the side menu.

The picture is a company file like any attachment (celerp.services.attachments); Company.settings
``logo`` records it: {url, filename, size, mime}. SVG is not taken: it can carry scripts, and
Celerp has nothing that cleans one."""
from __future__ import annotations

import io

from fastapi import HTTPException

from celerp.accounting_roles import refused
from celerp.services.attachments import company_file_name, delete_stored_file

MAX_LOGO_BYTES = 2 * 1024 * 1024
_MAX_LOGO_PIXELS = 16_000_000  # a small file can hold a huge picture, and opening it takes the memory
# The picture formats taken, by the name Pillow reads the content as, never by the file's own name.
LOGO_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}


def logo_mime(content: bytes) -> str:
    """The type of a logo upload, read from its content; refused when it is too large or is not a
    picture that opens."""
    from PIL import Image

    if len(content) > MAX_LOGO_BYTES:
        raise refused(413, "error.file_too_large", mb=MAX_LOGO_BYTES // 1024 // 1024)
    try:
        with Image.open(io.BytesIO(content), formats=list(LOGO_FORMATS)) as im:
            mime = LOGO_FORMATS[im.format]
            if im.width * im.height > _MAX_LOGO_PIXELS:
                raise ValueError("too many pixels to open")
            im.load()
    except Exception:  # whatever Pillow raises on bytes that are not such a picture
        raise _not_a_logo() from None
    return mime


def _not_a_logo() -> HTTPException:
    return refused(422, "company.err_logo_not_a_picture")


async def delete_logo_file(company_id, logo: dict | None) -> None:
    """Delete the file a removed or replaced ``logo`` setting named."""
    name = company_file_name(company_id, (logo or {}).get("url"))
    if name:
        await delete_stored_file(str(company_id), name.rpartition(".")[0], logo["mime"])
