# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""GEN-044: the company time zone list offers Asia/Bangkok beside Asia/Saigon for UTC+7, finds
either by city or by offset, and keeps every older saved value selectable."""

from __future__ import annotations

from zoneinfo import ZoneInfo

from ui.routes.settings import _TIMEZONES, _TZ_SEARCH, _tz_offset_str


def test_bangkok_is_listed_selectable_and_found_by_city_and_offset():
    assert "Asia/Bangkok" in _TIMEZONES and "Asia/Saigon" in _TIMEZONES
    ZoneInfo("Asia/Bangkok")  # what a save validates with
    assert _tz_offset_str("Asia/Bangkok") == "UTC+7" == _tz_offset_str("Asia/Saigon")
    assert "bangkok" in _TZ_SEARCH["Asia/Bangkok"].lower()
    assert "utc+7" in _TZ_SEARCH["Asia/Bangkok"].lower()
    by_offset = {tz for tz, text in _TZ_SEARCH.items() if "utc+7" in text.lower().split()}
    assert {"Asia/Bangkok", "Asia/Saigon", "Asia/Jakarta"} <= by_offset


def test_every_listed_zone_is_a_zone_the_server_accepts_and_has_a_search_text():
    assert set(_TZ_SEARCH) == set(_TIMEZONES)
    for tz in _TIMEZONES:
        ZoneInfo(tz)
