# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Each part B write is one transaction: a fault part way through filing a return, a contact CSV
import, a received e-invoice import or the tax identity upgrade leaves nothing behind (no event, the
lock date as it was, no partial contact list, no stored file or Received row), and the same step run
again afterwards completes."""
from __future__ import annotations

import inspect
import json
import sys
from contextlib import contextmanager

import pytest

from l10n_b_support import contact_state
from l10n_compliance_support import zz_modules  # noqa: F401 (fixture)
from tax_legacy_support import old_contact, upgrade_identities
from tax_money_support import line, ok
from test_l10n_contact_csv import _batch, _by_name, _record
from test_l10n_exchange import _import, _received, ubl
from test_l10n_tax_identities import _row
from test_l10n_tax_returns import _events, _file, _issued, _lock, _ph, _prepare, day, end, period
from test_tax_legacy_upgrade import _identity_company


class Fault(RuntimeError):
    """The injected failure."""


@contextmanager
def _fault(name: str, after: int = 0):
    """Every loaded celerp reference to the function ``name`` raises Fault from its call number
    ``after + 1`` on, whatever way the caller imported it."""
    refs = [m for m in list(sys.modules.values())
            if (getattr(m, "__name__", "") or "").startswith("celerp") and callable(vars(m).get(name))]
    assert refs, f"no celerp module holds {name}"
    original = vars(refs[0])[name]
    calls = {"n": 0}

    def _count():
        calls["n"] += 1
        if calls["n"] > after:
            raise Fault(name)

    if inspect.iscoroutinefunction(original):
        async def wrapper(*args, **kwargs):
            _count()
            return await original(*args, **kwargs)
    else:
        def wrapper(*args, **kwargs):
            _count()
            return original(*args, **kwargs)
    with pytest.MonkeyPatch.context() as mp:
        for module in refs:
            if vars(module)[name] is original:
                mp.setattr(module, name, wrapper)
        yield calls


async def _failed(request) -> None:
    """The request fails with the injected fault, raised through or answered as a server error."""
    try:
        r = await request
    except Fault:
        return
    assert r.status_code >= 500, r.text


async def test_x6_faults_leave_nothing_partial(client, session, zz_modules):
    # Filing: the lock move fails after the filed event is written; nothing lands.
    auth, c = await _ph(client, session)
    per = period("zzPH")
    await _issued(client, auth, "invoice", [line(100.0, c["vat"])], day())
    ret = await _prepare(client, auth, "2550Q", per)
    with _fault("write_period_lock"):
        await _failed(_file(client, auth, "2550Q", per, ret["digest"]))
    assert await _events(session, auth, "tax_return.filed") == []
    assert await _lock(client, auth) is None
    assert ok(await _file(client, auth, "2550Q", per, ret["digest"]))["status"] == "filed"
    assert await _lock(client, auth) == end()

    # Contact CSV: a fault on the second line leaves no contact from the file.
    lines = [_record(f"Line {n}", tax_ids=json.dumps([_row(f"{n}00000000")])) for n in (1, 2, 3)]
    with _fault("require_contact_write_fields", after=1):
        await _failed(client.post("/crm/contacts/import/batch", headers=auth["headers"], json={"records": lines}))
    assert await _by_name(client, auth) == {}
    assert (await _batch(client, auth, *lines))["created"] == 3
    found = await _by_name(client, auth)
    assert (await contact_state(client, auth, found["Line 2"]["entity_id"]))["tax_ids"] == [_row("200000000")]

    # Received e-invoice: recording fails after the original is stored; the file is deleted again.
    import celerp.services.attachments as attachments
    stored: list[dict] = []
    keep = attachments.store_file

    async def _kept(*args, **kwargs):
        meta = await keep(*args, **kwargs)
        stored.append(meta)
        return meta
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(attachments, "store_file", _kept)
        with _fault("record_received"):
            await _failed(_import(client, auth, ubl()))
    assert stored, "the original was never stored"
    for meta in stored:
        assert await attachments.get_backend().read(str(auth["company_id"]), meta["url"], 10**7) is None, meta
    assert await _received(client, auth) == []
    r = await _import(client, auth, ubl())
    assert r.status_code == 302, r.text
    assert len(await _received(client, auth)) == 1

    # Upgrade step: a fault on the second contact rolls the company back; a re-run completes.
    old = await _identity_company(client, session)
    ids = [await old_contact(session, old, f"Old {n}", f"{n}11111111") for n in (1, 2, 3)]
    with _fault("legacy_identity_row", after=1):
        with pytest.raises(Fault):
            await upgrade_identities(session, old)
    await session.rollback()
    session.expire_all()
    for cid in ids:
        state = await contact_state(client, old, cid)
        assert state.get("tax_id") and "tax_ids" not in state, state
    counts = await upgrade_identities(session, old)
    assert counts["tax_identities_moved"] == 4, counts
    for n, cid in enumerate(ids, 1):
        assert (await contact_state(client, old, cid))["tax_ids"] == [
            {"scheme": "ph-tin", "number": f"{n}11111111", "label": "", "valid_from": None}]
