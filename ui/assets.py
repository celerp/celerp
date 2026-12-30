# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

import hashlib
from functools import cache
from pathlib import Path

_STATIC = Path(__file__).parent / "static"


@cache
def static_url(name: str) -> str:
    """Keep each page's scripts and styles in step with the running UI."""
    try:
        content = (_STATIC / name).read_bytes()
    except OSError:
        return f"/static/{name}"
    return f"/static/{name}?v={hashlib.sha256(content).hexdigest()[:12]}"
