# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The fixed asset rules are read through the shared keyed slot reader and behave as before:
duplicates of a core key and entries missing what their kind needs are skipped and named, the
registering module is known, and a rule is available only while the company uses its module."""
from __future__ import annotations

ZZ_MODULE = "celerp_l10n_zz"


def test_keyed_slot_shared_by_fixed_assets(zz):
    from celerp.modules.keyed_slot import KeyedSlot
    from celerp.modules.registry import _SETTINGS_KEY
    from celerp_fixed_assets.calc import methods, rules

    assert isinstance(rules.SLOT, KeyedSlot)
    built = rules.registry()
    assert built is rules.SLOT.registry()
    problems = {(p["module"], p["kind"], p["key"]): p["reason"] for p in built.problems}
    assert "amounts" in problems[(ZZ_MODULE, "method", "zz_broken")]
    assert "core" in problems[(ZZ_MODULE, "method", "straight_line")]
    assert isinstance(built.rules["method"]["straight_line"], methods.StraightLine)
    assert "zz_fixed_rate" in built.rules["method"] and "zz_broken" not in built.rules["method"]

    assert rules.module_of("method", "zz_fixed_rate") == (ZZ_MODULE, "ZZ localization")
    assert rules.module_of("method", "straight_line") is None
    assert rules.is_available("method", "zz_fixed_rate", {}) is True
    assert rules.is_available("method", "zz_fixed_rate", {_SETTINGS_KEY: ["celerp-fixed-assets"]}) is False
    assert rules.is_available("method", "straight_line", {_SETTINGS_KEY: ["celerp-fixed-assets"]}) is True
    assert rules.is_available("method", "no_such_method", {}) is False
    # The same entries build once.
    assert rules.registry() is built
