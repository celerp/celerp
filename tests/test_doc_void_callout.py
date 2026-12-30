# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""GEN-079: the void notice says why the document was voided (the doc.voided event's reason),
who voided it and when; with no reason it says only who and when."""
from __future__ import annotations

from bs4 import BeautifulSoup
from fasthtml.common import to_xml

from ui.i18n import t
from ui.routes.documents import _void_callout

_EVENT = {"event_type": "doc.voided", "ts": "2026-12-23T22:18:20+00:00", "actor_name": "Demo Admin",
          "actor_key": "u1", "data": {"reason": "Customer cancelled the order", "pre_void_status": "sent"}}


def _text(event) -> str:
    return BeautifulSoup(to_xml(_void_callout(event, "UTC")), "html.parser").get_text(" ", strip=True)


def test_the_void_notice_gives_the_reason_who_and_when():
    text = _text(_EVENT)
    assert text.startswith("Voided 2026-12-23 22:18 by Demo Admin"), text
    assert f"{t('label.reason')}: Customer cancelled the order" in text


def test_without_a_reason_it_says_only_who_and_when():
    for data in ({}, {"reason": ""}, {"reason": "   "}):
        text = _text({**_EVENT, "data": data})
        assert text == "Voided 2026-12-23 22:18 by Demo Admin", text


def test_the_reason_is_text_never_markup():
    html = to_xml(_void_callout({**_EVENT, "data": {"reason": "<b>x</b>"}}, "UTC"))
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html

def test_the_void_notice_is_the_neutral_callout():
    """GEN-101: a void document is not live: its notice is the gray callout, never the blue info one."""
    for event in (_EVENT, None):
        cls = BeautifulSoup(to_xml(_void_callout(event, "UTC")), "html.parser").div["class"]
        assert "flash--muted" in cls and "flash--info" not in cls, cls
