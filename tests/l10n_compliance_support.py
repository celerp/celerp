# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Test support: the fixture compliance modules of zzPH, zzES and zzET, admitted the way the
module loader admits a module that is not Celerp's own."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

MODULES = Path(__file__).resolve().parent / "fixtures" / "l10n" / "modules"
COUNTRY_MODULE = {"zzPH": "celerp_l10n_zzph", "zzES": "celerp_l10n_zzes", "zzET": "celerp_l10n_zzet"}


def admit(monkeypatch, *names: str, handlers: dict[tuple[str, str], str] | None = None):
    """Admit, register and list as loaded each fixture module in ``names`` for as long as the
    caller's fixture lasts. ``handlers`` swaps the handler of a (kind, key) entry for another
    ``module.path:Name``, so a test can plant a raising or misshapen one."""
    from celerp.modules import loader, slots
    from celerp.modules.loader import _check_slot_contracts, _register_locales, _runtime_keys, read_manifest

    if str(MODULES) not in sys.path:
        sys.path.insert(0, str(MODULES))
    loaded = list(loader._loaded)
    for name in names:
        path = MODULES / name
        manifest = read_manifest(path)
        _check_slot_contracts(path, manifest["slots"], first_party=False)
        _register_locales(name, path, manifest)
        loaded.append(manifest)
        for item in manifest["slots"]["tax_compliance"]:
            swap = (handlers or {}).get((item["kind"], item["key"]))
            slots.register("tax_compliance", {**item, **({"handler": swap} if swap else {}), **_runtime_keys(name, False)})
    monkeypatch.setattr(loader, "_loaded", loaded)
    yield [MODULES / name for name in names]
    for name in names:
        slots.unregister_module(name)


@pytest.fixture
def zz_modules(monkeypatch):
    """Every fixture country module admitted for the test."""
    yield from admit(monkeypatch, *COUNTRY_MODULE.values())
