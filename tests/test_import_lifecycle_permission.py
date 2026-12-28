# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Someone who may import but may not issue documents or record payments: a record that
needs the missing permission is refused by name and never written, and the drafts in the
same file are imported."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from celerp.models.accounting import UserCompany
from celerp.models.company import Company, Location, User
from celerp.models.ledger import LedgerEntry
from test_helpers import make_authed_token, message_texts, provision_company_books


async def _manager_without(session, *perms: str) -> tuple[uuid.UUID, dict]:
    company_id, user_id = uuid.uuid4(), uuid.uuid4()
    session.add(User(id=user_id, email=f"m-{user_id.hex[:8]}@example.test", name="Manager",
                     auth_hash="x", is_active=True))
    await session.flush()
    session.add(Company(id=company_id, name="Drafts", slug=f"drafts-{company_id.hex[:8]}",
                        settings={"role_grants": {p: ["admin", "owner"] for p in perms}}))
    await session.flush()
    session.add(Location(id=uuid.uuid4(), company_id=company_id, name="Main", type="warehouse", is_default=True))
    session.add(UserCompany(id=uuid.uuid4(), user_id=user_id, company_id=company_id, role="manager", is_active=True))
    await provision_company_books(session, company_id)
    await session.commit()
    token = await make_authed_token(session, str(user_id), str(company_id), "manager")
    return company_id, {"Authorization": f"Bearer {token}"}


def _record(kind: str, ref: str, status: str, **extra) -> dict:
    return {"entity_id": f"{kind}:{ref}", "event_type": f"{kind}.created", "source": "import",
            "idempotency_key": f"imp:{ref}",
            "data": {"ref_id": ref, "status": status, "issue_date": "2026-03-01", "line_items": [],
                     "subtotal": 100, "tax": 0, "total": 100, **extra}}


async def _written(session, company_id) -> set[str]:
    return set((await session.execute(select(LedgerEntry.entity_id).where(
        LedgerEntry.company_id == company_id,
        LedgerEntry.event_type.in_(["doc.created", "list.created"])))).scalars().all())


@pytest.mark.asyncio
@pytest.mark.parametrize("perm,refused", [
    ("finalize_documents", {"status": "sent"}),
    ("record_payments", {"status": "paid", "amount_paid": 100}),
])
async def test_documents_import_refuses_only_the_records_the_person_may_not_issue(client, session, perm, refused):
    company_id, headers = await _manager_without(session, perm)
    records = [_record("doc", "D-1", "draft", doc_type="invoice"),
               _record("doc", "D-2", doc_type="invoice", **refused),
               _record("doc", "D-3", "draft", doc_type="invoice")]
    r = await client.post("/docs/import/batch", headers=headers, json={"records": records})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] == 2
    assert len(body["errors"]) == 1 and message_texts(body["errors"])[0].startswith("doc:D-2: ")
    assert await _written(session, company_id) == {"doc:D-1", "doc:D-3"}


@pytest.mark.asyncio
async def test_lists_import_refuses_only_the_records_the_person_may_not_issue(client, session):
    company_id, headers = await _manager_without(session, "finalize_documents")
    records = [_record("list", "L-1", "draft"), _record("list", "L-2", "sent"), _record("list", "L-3", "draft")]
    r = await client.post("/lists/import/batch", headers=headers, json={"records": records})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"] == 2
    assert len(body["errors"]) == 1 and message_texts(body["errors"])[0].startswith("list:L-2: ")
    assert await _written(session, company_id) == {"list:L-1", "list:L-3"}
