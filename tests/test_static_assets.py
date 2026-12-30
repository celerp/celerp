# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A page must load the scripts and styles it was shipped with, even after an update."""

import hashlib
import re

from shipped_sources import MODULE_ROOT, REPO, UI_ROOT


def test_shell_heads_link_the_current_files():
    from bs4 import BeautifulSoup
    from fasthtml.common import to_xml
    from ui.components.shell import auth_shell, minimal_shell

    def expected(name):
        content = (REPO / "ui" / "static" / name).read_bytes()
        return f"/static/{name}?v={hashlib.sha256(content).hexdigest()[:12]}"

    head = BeautifulSoup(to_xml(minimal_shell()), "html.parser").head
    scripts = [tag["src"] for tag in head.select("script[src]")]
    assert scripts[:3] == [expected(name) for name in ("htmx.min.js", "celerp-dom.js", "celerp-page.js")]
    auth_head = BeautifulSoup(to_xml(auth_shell()), "html.parser").head
    for page_head in (head, auth_head):
        assert page_head.select_one('link[rel="stylesheet"]')["href"] == expected("app.css")


def test_static_url_changes_with_content_on_restart(tmp_path, monkeypatch):
    from ui import assets

    monkeypatch.setattr(assets, "_STATIC", tmp_path)
    file = tmp_path / "example.js"
    file.write_bytes(b"old")
    try:
        first = assets.static_url(file.name)
        assert first.startswith("/static/example.js?v=")
        file.write_bytes(b"new")
        assert assets.static_url(file.name) == first
        assets.static_url.cache_clear()  # A fresh process after an update.
        assert assets.static_url(file.name) != first
    finally:
        assets.static_url.cache_clear()


def test_missing_static_file_has_no_version():
    from ui.assets import static_url

    assert static_url("missing.js") == "/static/missing.js"


def test_script_and_stylesheet_addresses_go_through_static_url():
    # Include inline HTML and JavaScript. The generated Try again route has its own version.
    address = re.compile(r"(?<!\w)/static/[^<>\n;]*?\.(?:m?js|css)\b")
    found = []
    for root in (UI_ROOT, MODULE_ROOT):
        for path in (REPO / root).rglob("*"):
            relative = path.relative_to(REPO)
            if path.suffix not in {".py", ".js", ".mjs", ".html", ".css"} or "tests" in relative.parts:
                continue
            for url in address.findall(path.read_text(encoding="utf-8")):
                if url != "/static/try-again/{lang}.js":
                    found.append((str(relative), url))
    assert not found, found
