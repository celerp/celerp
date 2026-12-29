# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""The compliance credential store: a stored credential is ciphertext under a key file outside
the database, shown by label and fingerprint only; the key file is created once even when two
processes start at the same time; a module reads a secret only through its handle inside the
scope core opens for one of that company's operations."""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from celerp.models.projections import Projection

from l10n_b_support import ui, zz_company
from l10n_c_support import data_dir, governed, obliged, op_company, store_credential  # noqa: F401 (fixture)
from l10n_compliance_support import admit, zz_modules  # noqa: F401 (fixture)
from tax_money_support import company, doc, finalized, line, ok

SECRET = b"authority-secret-1"
REENTER = "Re-enter this credential"
KEY_UNREADABLE = "The credential key file could not be read"


def _fingerprint(secret: bytes) -> str:
    return hashlib.sha256(secret).hexdigest()[:16]


async def _open_invoice_operation(session, auth, module: str) -> str:
    """A pending invoice operation of the company, opened through the operations store."""
    from celerp.compliance import operations
    op = await operations.open_operation(
        session, auth["company_id"], document_id="doc-cred-1", kind="invoice", series="INV",
        number="INV-0001", module=module, module_version="0.1.0", actor="test", submission={})
    await session.commit()
    return op


class PeekTransport:
    """An invoice transport that reads its credential through the handle, recording what it got."""

    SEEN: list = []

    @staticmethod
    def send(operation: dict, handle: str) -> dict:
        from celerp.modules.api import credential
        PeekTransport.SEEN.append(credential(handle))
        if len(PeekTransport.SEEN) == 1:
            raise TimeoutError("the authority did not answer")
        return {"state": "accepted", "authority_ids": {"receipt": "R1"}, "message": ""}

    query = send


async def test_credential_store_encrypted(client, session, zz_modules, data_dir, caplog):
    """[S2] [V3] [X1] The row holds ciphertext; page and API show label and fingerprint only;
    no log line carries the secret; restored without the key the credential reads "Re-enter
    this credential" and its operation stays pending; each V3 case gives its outcome."""
    from celerp.compliance import operations
    from celerp.compliance.scheduler import send_due
    from celerp.models.compliance import ComplianceCredentialRow

    import celerp_l10n_zzph.compliance as zzph

    caplog.set_level(logging.DEBUG)
    auth = await zz_company(client, session, "zzPH")
    stored = ok(await store_credential(client, auth, "celerp_l10n_zzph", SECRET))
    assert set(stored) == {"handle", "label", "fingerprint", "module", "created_at"}
    assert stored["fingerprint"] == _fingerprint(SECRET)
    assert stored["label"] == "Authority certificate" and stored["module"] == "celerp_l10n_zzph"

    row = (await session.execute(select(ComplianceCredentialRow).where(
        ComplianceCredentialRow.handle == stored["handle"]))).scalar_one()
    assert SECRET not in bytes(row.ciphertext) and len(bytes(row.nonce)) == 12
    assert row.company_id == auth["company_id"] and row.ended_at is None
    assert (data_dir / "compliance.key").stat().st_size == 32

    listed = await client.get("/compliance/credentials", headers=auth["headers"])
    assert listed.status_code == 200
    assert [(r["label"], r["fingerprint"]) for r in listed.json()] == [("Authority certificate", _fingerprint(SECRET))]
    page = await ui(auth, "GET", "/settings/tax-compliance/credentials")
    assert page.status_code == 200 and _fingerprint(SECRET) in page.text and "Authority certificate" in page.text
    for text in (listed.text, page.text, caplog.text):
        assert SECRET.decode() not in text

    # Restored onto a machine with another key: the row cannot be decrypted, and an operation
    # opened before the restore waits unsent.
    await obliged(client, auth)
    op = await _open_invoice_operation(session, auth, "celerp_l10n_zzph")
    (data_dir / "compliance.key").write_bytes(os.urandom(32))
    listed = ok(await client.get("/compliance/credentials", headers=auth["headers"]))
    assert listed[0]["status"] == REENTER
    page = await ui(auth, "GET", "/settings/tax-compliance/credentials")
    assert REENTER in page.text
    zzph.CALLS.clear()
    await send_due(datetime.now(timezone.utc))
    assert await operations.state(session, await op_company(session, op), op) == "pending" and zzph.CALLS == []
    s1 = await ui(auth, "GET", "/settings/tax-compliance")
    assert REENTER in s1.text and stored["handle"] in s1.text and SECRET.decode() not in caplog.text

    # V3: each bad body names its field; another company's handle is not found.
    for body, files, field in (
        ({"label": "Cert", "module": "celerp_l10n_zzph"}, {"file": ("c.p12", b"", "application/octet-stream")}, "secret"),
        ({"label": "Cert", "module": "celerp_l10n_zzph"}, {"file": ("c.p12", b"x" * (64 * 1024 + 1), "application/octet-stream")}, "secret"),
        ({"label": "", "module": "celerp_l10n_zzph"}, {"file": ("c.p12", SECRET, "application/octet-stream")}, "label"),
        ({"label": "x" * 101, "module": "celerp_l10n_zzph"}, {"file": ("c.p12", SECRET, "application/octet-stream")}, "label"),
        ({"label": "Cert", "module": "celerp_l10n_zzet"}, {"file": ("c.p12", SECRET, "application/octet-stream")}, "module"),
    ):
        r = await client.post("/compliance/credentials", headers=auth["headers"], data=body, files=files)
        assert r.status_code == 422, (field, r.text)
        assert r.json()["detail"]["params"]["field"] == field
    pasted = await client.post("/compliance/credentials", headers=auth["headers"],
                               data={"label": "Pasted", "module": "celerp_l10n_zzph", "secret": ""})
    assert pasted.status_code == 422 and pasted.json()["detail"]["params"]["field"] == "secret"
    other = await company(session)
    for method, path in (("POST", f"/compliance/credentials/{stored['handle']}/replace"),
                         ("DELETE", f"/compliance/credentials/{stored['handle']}")):
        kwargs = {"data": {"label": "Cert"}, "files": {"file": ("c.p12", SECRET, "application/octet-stream")}} \
            if method == "POST" else {}
        r = await client.request(method, path, headers=other["headers"], **kwargs)
        assert r.status_code == 404, r.text
    deleted = await client.delete(f"/compliance/credentials/{stored['handle']}", headers=auth["headers"])
    assert deleted.status_code == 409 and op in deleted.json()["detail"]["message"]


_RACE = """
import sys
from celerp.compliance.credentials import load_key
sys.stdout.write(load_key().hex())
"""


async def test_credential_added_replaced_and_deleted_on_the_page(client, session, zz_modules, data_dir):
    """The credentials page adds a pasted secret, replaces it with an uploaded file and deletes
    it, each answer showing the list as it now stands by label and fingerprint."""
    auth = await zz_company(client, session, "zzPH")
    path = "/settings/tax-compliance/credentials"
    added = await ui(auth, "POST", path, data={"label": "Pasted key", "module": "celerp_l10n_zzph",
                                               "secret": "pasted-secret-1"})
    assert added.status_code == 200 and "Pasted key" in added.text
    assert _fingerprint(b"pasted-secret-1") in added.text
    handle = ok(await client.get("/compliance/credentials", headers=auth["headers"]))[0]["handle"]

    replaced = await ui(auth, "POST", f"{path}/{handle}/replace",
                        data={"label": "Uploaded key", "module": "celerp_l10n_zzph"},
                        files={"file": ("certificate.p12", b"uploaded-secret-2", "application/octet-stream")})
    assert replaced.status_code == 200 and "Uploaded key" in replaced.text
    assert _fingerprint(b"uploaded-secret-2") in replaced.text
    assert _fingerprint(b"pasted-secret-1") not in replaced.text
    listed = ok(await client.get("/compliance/credentials", headers=auth["headers"]))
    assert [r["label"] for r in listed] == ["Uploaded key"]

    deleted = await ui(auth, "POST", f"{path}/{listed[0]['handle']}/delete")
    assert deleted.status_code == 200 and "Uploaded key" not in deleted.text
    assert ok(await client.get("/compliance/credentials", headers=auth["headers"])) == []

    # The deleted credential's secret is gone from the database; its row stays as the record of
    # what was stored, by label and fingerprint.
    from sqlalchemy import select

    from celerp.models.compliance import ComplianceCredentialRow
    session.expire_all()
    [row] = (await session.execute(select(ComplianceCredentialRow).where(
        ComplianceCredentialRow.handle == handle))).scalars().all()
    assert (bytes(row.ciphertext), bytes(row.nonce)) == (b"", b"")
    assert (row.label, row.fingerprint) == ("Uploaded key", _fingerprint(b"uploaded-secret-2"))
    assert row.ended_at is not None


async def test_key_file_first_use_race(client, session, zz_modules, data_dir):
    """[X5] Two processes creating the key leave one 0600 file of 32 bytes that both use; an
    unreadable or short file refuses store and send, and leaves no readable credential."""
    from celerp.compliance import operations
    from celerp.compliance.credentials import CredentialKeyError, key_path, load_key, readable_handle
    from celerp.compliance.scheduler import send_due

    import celerp_l10n_zzph.compliance as zzph

    env = {**os.environ, "CELERP_DATA_DIR": str(data_dir)}
    procs = [subprocess.Popen([sys.executable, "-c", _RACE], env=env, stdout=subprocess.PIPE) for _ in range(2)]
    keys = [p.communicate(timeout=60)[0].decode() for p in procs]
    assert all(p.returncode == 0 for p in procs)
    assert keys[0] == keys[1] and len(bytes.fromhex(keys[0])) == 32
    assert key_path() == data_dir / "compliance.key"
    assert key_path().stat().st_mode & 0o777 == 0o600
    assert [p.name for p in data_dir.iterdir()] == ["compliance.key"]
    assert load_key().hex() == keys[0]

    auth = await zz_company(client, session, "zzPH")
    await obliged(client, auth)
    handle = ok(await store_credential(client, auth, "celerp_l10n_zzph"))["handle"]
    op = await _open_invoice_operation(session, auth, "celerp_l10n_zzph")
    for broken in ("short", "unreadable"):
        if broken == "short":
            key_path().write_bytes(os.urandom(16))
        else:
            key_path().write_bytes(os.urandom(32))
            key_path().chmod(0)
        with pytest.raises(CredentialKeyError, match=KEY_UNREADABLE):
            load_key()
        assert await readable_handle(session, auth["company_id"], "celerp_l10n_zzph") is None
        r = await store_credential(client, auth, "celerp_l10n_zzph", b"second")
        assert r.status_code == 409 and r.json()["detail"]["message"] == KEY_UNREADABLE
        zzph.CALLS.clear()
        await send_due(datetime.now(timezone.utc))
        assert await operations.state(session, await op_company(session, op), op) == "pending" and zzph.CALLS == []
        key_path().chmod(0o600)
        key_path().unlink()
    assert handle
    # Reading with the key file gone creates none: the stored credential asks to be re-entered.
    listed = ok(await client.get("/compliance/credentials", headers=auth["headers"]))
    assert [row["status"] for row in listed if row["handle"] == handle] == [REENTER]
    assert not key_path().exists()


async def test_credential_change_for_a_company_that_is_gone_is_refused(session):
    """A credential change whose company no longer exists answers 404 naming the company as
    unavailable, before anything is stored."""
    import uuid

    from fastapi import HTTPException

    from celerp.routers.tax_compliance import _locked
    from ui.i18n import t

    with pytest.raises(HTTPException) as exc:
        await _locked(session, uuid.uuid4())
    assert (exc.value.status_code, exc.value.detail) == (404, t("error.company_unavailable"))


def test_credential_label_is_trimmed_and_a_blank_one_refused():
    """A credential label is stored without its surrounding spaces; one of only spaces is refused
    when a label is required and means no change when it is optional."""
    from fastapi import HTTPException

    from celerp.routers.tax_compliance import _label

    assert _label("  Main key  ") == "Main key"
    assert _label("   ", required=False) is None
    with pytest.raises(HTTPException) as exc:
        _label("   ")
    assert exc.value.status_code == 422


async def test_ciphertext_bound_to_its_row(client, session, zz_modules, data_dir):
    """A credential's ciphertext copied onto another row of the same company does not decrypt
    there: that row reads "Re-enter this credential", and an operation asking for it inside its
    scope is refused with the same words. Deleting the older one by its handle, while only
    another module's operation is open, ends that one and leaves the newer."""
    from celerp.compliance import credentials
    from celerp.models.compliance import ComplianceCredentialRow

    auth = await zz_company(client, session, "zzPH")
    first = ok(await store_credential(client, auth, "celerp_l10n_zzph", SECRET))["handle"]
    second = ok(await store_credential(client, auth, "celerp_l10n_zzph", b"authority-secret-2"))["handle"]
    rows = {r.handle: r for r in (await session.execute(select(ComplianceCredentialRow).where(
        ComplianceCredentialRow.handle.in_([first, second])))).scalars()}
    rows[second].ciphertext, rows[second].nonce = rows[first].ciphertext, rows[first].nonce
    await session.commit()
    listed = ok(await client.get("/compliance/credentials", headers=auth["headers"]))
    assert {r["handle"]: r["status"] for r in listed} == {first: None, second: REENTER}
    await credentials.load(session, auth["company_id"], "celerp_l10n_zzph")
    with credentials.scope(auth["company_id"], "celerp_l10n_zzph"):
        assert credentials.credential(first) == SECRET
        with pytest.raises(credentials.CredentialUnavailable, match=REENTER):
            credentials.credential(second)
    await _open_invoice_operation(session, auth, "celerp_l10n_zzet")
    deleted = ok(await client.delete(f"/compliance/credentials/{first}", headers=auth["headers"]))
    assert deleted["handle"] == first
    listed = ok(await client.get("/compliance/credentials", headers=auth["headers"]))
    assert [r["handle"] for r in listed] == [second]


async def test_credential_only_inside_transport(client, session, monkeypatch, data_dir):
    """[S2] credential(handle) returns the secret inside a send_due transport call and inside
    record_chain.sign in the issue transaction, for that operation's company and module only;
    it raises elsewhere, for another company's or module's handle, or once ended; a replace
    mid-operation is used at its next call under the same handle."""
    from celerp.compliance import operations
    from celerp.compliance.credentials import scope
    from celerp.compliance.scheduler import send_due
    from celerp.modules.api import CredentialUnavailable, credential

    PeekTransport.SEEN.clear()
    for _ in admit(monkeypatch, "celerp_l10n_zzph", "celerp_l10n_zzes",
                   handlers={("authority_transport", "invoice"): "test_l10n_c_credentials:PeekTransport"}):
        auth = await zz_company(client, session, "zzPH")
        await obliged(client, auth)
        ph = ok(await store_credential(client, auth, "celerp_l10n_zzph", SECRET))["handle"]
        other = await zz_company(client, session, "zzPH")
        foreign = ok(await store_credential(client, other, "celerp_l10n_zzph", b"other-company"))["handle"]

        with pytest.raises(CredentialUnavailable):
            credential(ph)
        with scope(auth["company_id"], "celerp_l10n_zzph"):
            assert credential(ph) == SECRET
            with pytest.raises(CredentialUnavailable):
                credential(foreign)
        with scope(auth["company_id"], "celerp_l10n_zzes"):
            with pytest.raises(CredentialUnavailable):
                credential(ph)
        with pytest.raises(CredentialUnavailable):
            credential(ph)

        op = await _open_invoice_operation(session, auth, "celerp_l10n_zzph")
        now = datetime.now(timezone.utc)
        await send_due(now)
        assert PeekTransport.SEEN == [SECRET] and await operations.state(session, await op_company(session, op), op) == "sent"
        r = await client.post(f"/compliance/credentials/{ph}/replace", headers=auth["headers"],
                              data={"label": "Renewed"}, files={"file": ("c.p12", b"authority-secret-2", "application/octet-stream")})
        assert ok(r)["handle"] == ph and r.json()["fingerprint"] == _fingerprint(b"authority-secret-2")
        assert r.json()["label"] == "Renewed"
        await send_due(now + timedelta(minutes=2))
        assert PeekTransport.SEEN == [SECRET, b"authority-secret-2"]
        assert await operations.state(session, await op_company(session, op), op) == "accepted"
        with pytest.raises(CredentialUnavailable):
            credential(ph)

        # The issue transaction signs the record through the zzES chain inside the scope.
        es = await zz_company(client, session, "zzES")
        handle = (await governed(client, es, "zzES", secret=b"es-signing-key"))["handle"]
        doc_id = await doc(client, es, "invoice", [line(100.0)])
        await finalized(client, es, doc_id)
        company_id = await session.scalar(select(Projection.company_id).where(Projection.entity_id == doc_id))
        rows = await operations.for_document(session, company_id, doc_id)
        first = rows[0]
        assert first.signature == hmac.new(b"es-signing-key", bytes.fromhex(first.record_hash), hashlib.sha256).hexdigest()
        assert first.module == "celerp_l10n_zzes" and handle
        with pytest.raises(CredentialUnavailable):
            credential(handle)
