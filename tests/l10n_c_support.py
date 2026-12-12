# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Shared steps for the localization part C tests: a company under a tax authority obligation
whose compliance module is a fixture module, with a branch, a permit, a stored credential and
an approved, authorized module version, all through the compliance API."""
from __future__ import annotations

import io
import zipfile
from unittest.mock import AsyncMock

import pytest

from l10n_compliance_support import COUNTRY_MODULE, MODULES
from tax_money_support import ok

FROM = "2026-01-01"


@pytest.fixture()
def _mock_get_modules_default(monkeypatch):
    """Imported by a test module whose Modules page reads the real module list: it replaces
    the shared fixture that answers every module list empty, and answers the marketplace
    catalog empty so the page never reaches off this machine."""
    monkeypatch.setattr("ui.marketplace_catalog.fetch_catalog", AsyncMock(return_value=([], False)))
    yield


@pytest.fixture()
def module_dir(tmp_path, monkeypatch):
    """A module directory of the test's own."""
    d = tmp_path / "modules"
    d.mkdir()
    monkeypatch.setenv("MODULE_DIR", str(d))
    return d


def module_zip(manifest_extra: str = "", *, version: str = "0.1.0", name: str = "zzph_compliance") -> bytes:
    """The zzPH fixture module as a zip at ``version`` under the module name ``name`` (by default
    renamed as a module of the user's own), its manifest gaining ``manifest_extra`` keys."""
    buf = io.BytesIO()
    root = MODULES / "celerp_l10n_zzph"
    with zipfile.ZipFile(buf, "w") as zf:
        for path in root.glob("*.py"):
            text = path.read_text()
            if path.name == "__init__.py":
                text = text.replace('"version": "0.1.0",', f'"version": "{version}",\n    ' + manifest_extra, 1)
            zf.writestr(f"{name}/{path.name}", text.replace("celerp_l10n_zzph", name))
    return buf.getvalue()


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    """A data directory of the test's own, so the credential key file starts absent."""
    from celerp.config import settings
    d = tmp_path / "data"
    d.mkdir()
    monkeypatch.setattr(settings, "data_dir", d)
    monkeypatch.setenv("CELERP_DATA_DIR", str(d))
    return d


async def obligation(client, auth) -> dict:
    return ok(await client.get("/compliance/obligation", headers=auth["headers"]))


async def put_obligation(client, auth, value: dict, digest: str | None = None, headers: dict | None = None):
    """Write the whole ``tax_compliance`` value with the digest last read (read now when not given)."""
    if digest is None:
        digest = (await obligation(client, auth))["digest"]
    return await client.put("/compliance/obligation", headers=headers or auth["headers"],
                            json={"tax_compliance": value, "digest": digest})


async def obliged(client, auth, country: str = "zzPH") -> str:
    """Put the company under an obligation, from ``FROM`` with no end, whose module is
    ``country``'s fixture module, with no branches yet. Returns the module name."""
    module = COUNTRY_MODULE[country]
    r = await put_obligation(client, auth, {
        "obligation": {"country": country, "module": module, "from": FROM, "to": None}, "branches": []})
    assert r.status_code == 200, r.text
    return module


async def op_company(session, operation_id: str):
    """The company a statutory operation belongs to: the operation is read through it."""
    from sqlalchemy import select

    from celerp.models.compliance import StatutoryOperationRow as Row
    return await session.scalar(select(Row.company_id).where(Row.operation_id == operation_id, Row.seq == 1))


async def first_location(client, auth) -> str:
    """The company's first location, a warehouse added when it has none yet."""
    rows = ok(await client.get("/companies/me/locations", headers=auth["headers"]))
    rows = rows.get("items", rows) if isinstance(rows, dict) else rows
    if not rows:
        return ok(await client.post("/companies/me/locations", headers=auth["headers"],
                                    json={"name": "Main warehouse", "type": "warehouse", "is_default": True}))["id"]
    return rows[0]["id"]


async def store_credential(client, auth, module: str, secret: bytes = b"authority-secret-1",
                           label: str = "Authority certificate"):
    return await client.post("/compliance/credentials", headers=auth["headers"],
                             data={"label": label, "module": module},
                             files={"file": ("certificate.p12", secret, "application/octet-stream")})


async def record(client, auth, kind: str, **fields):
    return await client.post("/compliance/records", headers=auth["headers"], json={"kind": kind, **fields})


async def governed(client, auth, country: str = "zzPH", *, secret: bytes = b"authority-secret-1",
                   authorize: bool = True) -> dict:
    """Put the company under an obligation whose module is ``country``'s fixture module from
    ``FROM``, with one branch on its first location holding a permit, a stored credential when
    the module sends to the authority or signs records, an approved baseline and, unless
    ``authorize`` is false, express authorization of it. Returns the module, branch id and
    credential handle (None when the module takes no credential)."""
    from celerp.compliance import credentials, entries

    module = await obliged(client, auth, country)
    location = await first_location(client, auth)
    r = await client.post("/compliance/branches", headers=auth["headers"], json={
        "location_id": location, "pos": "POS-1",
        "permit": {"reference": "PTU-0001", "scope": "invoices", "from": FROM, "to": None}})
    assert r.status_code == 200, r.text
    branch = r.json()["branch_id"]
    takes = any(entries.keys_of(module, kind) for kind in credentials.CREDENTIAL_KINDS)
    handle = ok(await store_credential(client, auth, module, secret))["handle"] if takes else None
    ok(await record(client, auth, "approval", reference="AUTH-REF-1"))
    if authorize:
        ok(await record(client, auth, "authorization", reference="AUTH-REF-1",
                        module_version=(await baseline_version(client, auth))))
    return {"module": module, "branch_id": branch, "handle": handle}


async def baseline_version(client, auth) -> str:
    rows = ok(await client.get("/compliance/records", headers=auth["headers"]))
    return next(r for r in rows if r["kind"] == "approval")["module_version"]
