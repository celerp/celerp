# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-117: a static script's address carries a version taken from the file's own content, as
app.css does, so a browser never keeps running the old script after an update."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import pytest
from fasthtml.common import to_xml

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "ui" / "static"
# A quoted address of a file under /static, as source code would link it by hand.
_LITERAL = re.compile(r"""["']/static/[^"'?{}]+\.(?:js|css)["']""")
_SRC = re.compile(r"""<script[^>]*\ssrc="([^"]+)\"""")


def _sources() -> list[Path]:
    return [p for top in ("ui", "default_modules") for p in sorted((ROOT / top).rglob("*.py"))
            if "tests" not in p.parts]


def test_no_static_script_or_stylesheet_is_linked_by_a_hand_written_address():
    """Every link goes through static_url, which adds the version. A quoted "/static/x.js"
    in the source is a link without one."""
    found = [f"{p.relative_to(ROOT)}:{n}: {m.group(0)}"
             for p in _sources() for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
             for m in _LITERAL.finditer(line)]
    assert not found, "linked without a version (use ui.components.encode.static_url):\n" + "\n".join(found)


def test_every_script_of_the_page_shell_carries_its_files_version():
    from ui.components.shell import client_scripts

    srcs = _SRC.findall("".join(to_xml(s) for s in client_scripts("en")))
    static = [s for s in srcs if s.startswith("/static/") and "/try-again/" not in s]
    assert {s.split("?")[0] for s in static} >= {"/static/htmx.min.js", "/static/celerp-dom.js", "/static/celerp-page.js"}
    for src in srcs:
        assert re.search(r"\?v=[0-9a-f]{8,}$", src), f"no version: {src}"
    for src in static:
        path, version = src.split("?v=")
        assert version == hashlib.md5((STATIC / path.removeprefix("/static/")).read_bytes()).hexdigest()[:8], src


@pytest.mark.parametrize("name", ["bank-page.js", "currency-guess.js", "vendor/chartjs/chart.umd.min.js",
                                  "vendor/intl-tel-input/intlTelInputWithUtils.min.js", "app.css"])
def test_the_version_is_the_files_content(name):
    from ui.components.encode import static_url

    assert static_url(name) == f"/static/{name}?v={hashlib.md5((STATIC / name).read_bytes()).hexdigest()[:8]}"


def test_the_version_follows_the_content(tmp_path, monkeypatch):
    from ui.components import encode

    monkeypatch.setattr(encode, "_STATIC_DIR", tmp_path)
    encode._static_version.cache_clear()
    try:
        (tmp_path / "a.js").write_text("one")
        first = encode.static_url("a.js")
        encode._static_version.cache_clear()
        (tmp_path / "a.js").write_text("two")
        assert encode.static_url("a.js") != first and first.startswith("/static/a.js?v=")
        with pytest.raises(FileNotFoundError):
            encode.static_url("missing.js")
    finally:
        encode._static_version.cache_clear()
