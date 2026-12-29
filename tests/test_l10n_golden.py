# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""A new company in every country starts exactly as it did before the country tax material
moved out of core into the country packs.

For each country code (and for no country, and for a code Celerp has no rates for) a company is
registered and named in that country over HTTP, as setup does; its currency, taxes, the pack it
was localized from and its chart of accounts are flattened to leaf paths, and each leaf is
compared, as a sha256 of its canonical JSON, with tests/golden/l10n_seed_pin.json. The file holds
hashes only, so no country data sits in core. It was written from the release before the move:

    CELERP_L10N_GOLDEN_WRITE=<path to the golden file> pytest tests/test_l10n_golden.py \
        -o addopts="" -W ignore::pytest.PytestUnknownMarkWarning -q

run in a worktree of that release with this file copied in. With the variable set, each case
writes its leaves instead of comparing. The seed comparison needs the real packs (marker
``real_packs``: ``scripts/l10n_packs.py fetch`` first).

That file is never rewritten: it is the proof that the packs as first extracted (each country
at the version PIN_VERSIONS names) seed what core did. A later pack version whose seeds change on
purpose comes with its own expectation, tests/golden/l10n_seed_<code>_<version>.json (the leaves
of that one code, as the write mode gives them), added by the change that moves the lock to it.
Each country is compared with the file for the version its lock entry names; a version with
neither fails, with or without the packs. A code Celerp has no rates for is refused at setup and starts as no country does.
The pin also holds the setup country list of its release; the list now grows with the lock, so
it is checked on its own: every country the pin offered is still offered under the same name.

The chart of accounts is core's, not a pack's: every country starts with the same rows, and core
changes them on purpose. So the ``chart`` leaves of every country are compared with
tests/golden/l10n_default_chart.json instead of the pack expectation, and that file also holds
the hash of DEFAULT_CHART_OF_ACCOUNTS. The pin's ``_chart`` entry and chart leaves stay as the
pin's release had them and are not read. A change to the default chart rewrites it in the same
commit, with the chart write mode (no real packs needed):

    CELERP_L10N_CHART_WRITE=tests/golden/l10n_default_chart.json pytest tests/test_l10n_golden.py \
        -k chart -o addopts="" -q
"""
from __future__ import annotations

import hashlib
import json
import os
import uuid
from pathlib import Path

import pytest

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
GOLDEN = GOLDEN_DIR / "l10n_seed_pin.json"
CHART = GOLDEN_DIR / "l10n_default_chart.json"
LOCK = Path(__file__).resolve().parents[1] / "celerp" / "localization" / "packs.lock.json"
CHART_PREFIX = "chart["
SETUP_PREFIX = "setup_options["
# The pack version each country's lock entry named when the pin was written.
PIN_VERSIONS = {"TH": "2026.1", "SG": "2026.1", "MY": "2026.2", "PH": "2026.1", "ID": "2026.1",
                "VN": "2026.1", "AU": "2026.1", "NZ": "2026.1", "GB": "2026.1", "DE": "2026.1",
                "FR": "2026.1", "ES": "2026.1", "IT": "2026.1", "PT": "2026.1", "US": "2026.1",
                "CA": "2026.2", "MX": "2026.1", "IN": "2026.2", "JP": "2026.1", "AE": "2026.1",
                "SA": "2026.1", "ET": "2026.2"}
CODES = tuple(PIN_VERSIONS)


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash(value) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _leaves(value, path: str = ""):
    if isinstance(value, dict) and value:
        for key, item in value.items():
            yield from _leaves(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list) and value:
        for i, item in enumerate(value):
            yield from _leaves(item, f"{path}[{i}]")
    else:
        yield path, value


def _golden(golden_dir: Path = GOLDEN_DIR) -> dict:
    path = golden_dir / GOLDEN.name
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _pinned(code: str, lock: dict) -> bool:
    """True when ``code`` is compared with the pin: no country, or the pack version the pin holds
    for that country."""
    return code not in lock or lock[code]["version"] == PIN_VERSIONS.get(code)


def _pack_leaves(code: str, lock: dict, golden_dir: Path) -> dict:
    if _pinned(code, lock):
        pin = _golden(golden_dir)
        assert code in pin, f"no golden leaves for {code!r}"
        # The pin's taxes_seeded_for named the pack the taxes came from; settings.localization does since.
        return {("localization" if p == "taxes_seeded_for" else p): h for p, h in pin[code].items()}
    version = lock[code]["version"]
    path = golden_dir / f"l10n_seed_{code}_{version}.json"
    assert path.is_file(), f"no expected seeds for {code} at pack version {version}: add tests/golden/{path.name}"
    return json.loads(path.read_text(encoding="utf-8"))


def expected_leaves(code: str, lock: dict, golden_dir: Path = GOLDEN_DIR) -> dict:
    """The leaves a new company in ``code`` must have: its pack's leaves for the version ``lock``
    names, with the chart leaves taken from core's chart expectation. The setup country list the
    pin also holds is compared on its own (test_setup_still_offers_every_pinned_country)."""
    pack = {p: h for p, h in _pack_leaves(code, lock, golden_dir).items()
            if not p.startswith((CHART_PREFIX, SETUP_PREFIX))}
    return pack | json.loads((golden_dir / CHART.name).read_text(encoding="utf-8"))["leaves"]


def _write(target: str, key: str, value) -> None:
    path = Path(target)
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    data[key] = value
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")


async def _snapshot(client, code: str) -> dict:
    from celerp.tax_regimes import get_regime, tax_countries

    r = await client.post("/auth/register", json={
        "company_name": f"Golden {code or 'none'}", "email": f"golden-{uuid.uuid4().hex[:8]}@example.com",
        "name": "Owner", "password": "pwvalid1"})
    assert r.status_code == 200, r.text
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    if code:
        # As setup names the country (apply_company_setup), with the country's own currency chosen:
        # store the currency, save the country, then preview and confirm its pack.
        if code in tax_countries():
            r = await client.patch("/companies/me/books", headers=h, json={"currency": get_regime(code)["currency"]})
            assert r.status_code == 200, r.text
        r = await client.patch("/companies/me", headers=h, json={"settings": {"country": code}})
        if code in tax_countries():
            assert r.status_code == 200, r.text
            preview = await client.post("/settings/taxes/localization/preview", headers=h)
            assert preview.status_code == 200, preview.text
            r = await client.post("/settings/taxes/localization/confirm", headers=h, json={
                "binding": preview.json()["fingerprint"], "idempotency_key": uuid.uuid4().hex})
            assert r.status_code == 200, r.text
        else:
            # A code Celerp has no rates for is refused with the reason; the company stays on Other country.
            assert r.status_code == 422 and code in r.text, r.text
    settings = (await client.get("/companies/me", headers=h)).json()["settings"]
    localization = settings.get("localization")
    chart = (await client.get("/accounting/chart", headers=h)).json()["items"]
    return {
        "currency": settings.get("currency"),
        "taxes": settings.get("taxes"),
        "localization": {k: localization[k] for k in ("country", "version")} if localization else None,
        "chart": [[a["code"], a["name"], a["account_type"], a["parent_code"]] for a in chart],
    }


@pytest.mark.real_packs
@pytest.mark.parametrize("code", CODES + ("", "XX"))
async def test_l10n_seed_matches_pin_golden(client, code):
    from celerp.localization import _lock

    snapshot = await _snapshot(client, code)
    target = os.environ.get("CELERP_L10N_GOLDEN_WRITE")
    if target:
        _write(target, code, {path: _hash(value) for path, value in _leaves(snapshot)})
        return
    lock = _lock() or {}
    leaves = {path: _hash(value) for path, value in _leaves(snapshot)}
    # A code Celerp has no rates for starts as no country does.
    expected = expected_leaves(code if not code or code in lock else "", lock)
    added = sorted(set(leaves) - set(expected))
    removed = sorted(set(expected) - set(leaves))
    changed = sorted(p for p in set(leaves) & set(expected) if leaves[p] != expected[p])
    assert not (added or removed or changed), (
        f"country {code or '(none)'}: added {added}, removed {removed}, changed {changed}")


@pytest.mark.real_packs
def test_setup_still_offers_every_pinned_country():
    """Setup offers every country the pin's release offered, under the same name; every other
    country it lists has its pack, and Other country comes last."""
    from celerp.tax_regimes import tax_countries
    from ui.routes.setup import tax_country_options

    options = tax_country_options()
    pin = _golden()[""]
    count = len({p.split("]")[0] for p in pin if p.startswith(SETUP_PREFIX)})
    pinned = {(pin[f"{SETUP_PREFIX}{i}][0]"], pin[f"{SETUP_PREFIX}{i}][1]"]) for i in range(count)}
    assert pinned <= {(_hash(code), _hash(str(name))) for code, name in options}
    assert options[-1][0] == "" and all(code in tax_countries() for code, _ in options[:-1])


async def test_chart_rows_unchanged(client):
    """The default chart, and the chart a new company starts with, are the ones the chart
    expectation records."""
    from celerp_accounting.routes import DEFAULT_CHART_OF_ACCOUNTS

    chart = {"_chart": _hash(DEFAULT_CHART_OF_ACCOUNTS),
             "leaves": {p: _hash(v) for p, v in _leaves((await _snapshot(client, ""))["chart"], "chart")}}
    target = os.environ.get("CELERP_L10N_CHART_WRITE")
    if target:
        Path(target).write_text(json.dumps(chart, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        return
    assert chart == json.loads(CHART.read_text(encoding="utf-8"))


def test_every_locked_pack_version_has_its_expectation():
    """The lock never moves a country to a pack version without the seeds expected of it. This
    needs no packs, so it fails on the change that moves the lock."""
    lock = json.loads(LOCK.read_text(encoding="utf-8"))
    assert set(CODES) <= set(lock)
    for code in CODES:
        assert _pack_leaves(code, lock, GOLDEN_DIR)


def _golden_dir(tmp_path: Path) -> Path:
    (tmp_path / GOLDEN.name).write_text(json.dumps({
        "TH": {"taxes[0].rate": "pin", "chart[0][0]": "old core"}, "": {"taxes_seeded_for": "none"}}), encoding="utf-8")
    (tmp_path / "l10n_seed_TH_2027.1.json").write_text(
        json.dumps({"taxes[0].rate": "later", "chart[0][0]": "old core"}), encoding="utf-8")
    (tmp_path / CHART.name).write_text(json.dumps({"_chart": "core", "leaves": {"chart[0][0]": "core"}}),
                                       encoding="utf-8")
    return tmp_path


def test_a_pinned_pack_version_is_compared_with_the_pin(tmp_path):
    golden = _golden_dir(tmp_path)
    lock = {"TH": {"version": PIN_VERSIONS["TH"]}}
    assert expected_leaves("TH", lock, golden) == {"taxes[0].rate": "pin", "chart[0][0]": "core"}
    assert expected_leaves("", lock, golden) == {"localization": "none", "chart[0][0]": "core"}


def test_another_countrys_pinned_version_is_not_the_pin(tmp_path):
    """A country whose pack moves to the version another country was pinned at needs its own
    expectation: the pin holds each country at its own version."""
    later = next(v for v in PIN_VERSIONS.values() if v != PIN_VERSIONS["TH"])
    with pytest.raises(AssertionError, match=f"TH at pack version {later}"):
        expected_leaves("TH", {"TH": {"version": later}}, _golden_dir(tmp_path))


def test_a_later_pack_version_is_compared_with_its_own_expectation(tmp_path):
    golden = _golden_dir(tmp_path)
    assert expected_leaves("TH", {"TH": {"version": "2027.1"}}, golden) == {
        "taxes[0].rate": "later", "chart[0][0]": "core"}
    pin = (golden / GOLDEN.name).read_bytes()
    with pytest.raises(AssertionError, match=r"TH at pack version 2027\.2: add tests/golden/l10n_seed_TH_2027\.2\.json"):
        expected_leaves("TH", {"TH": {"version": "2027.2"}}, golden)
    assert (golden / GOLDEN.name).read_bytes() == pin
