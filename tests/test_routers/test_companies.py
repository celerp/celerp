# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

from __future__ import annotations

import pytest
from ui.i18n import refusal_text, t


async def _headers(client) -> dict:
    r = await client.post(
        "/auth/register",
        json={"company_name": "Acme", "email": "admin@acme.example", "name": "Admin", "password": "pwvalid1"},
    )
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.mark.asyncio
async def test_companies_me_patch_and_locations(client):
    headers = await _headers(client)

    r = await client.get("/companies/me", headers=headers)
    assert r.status_code == 200
    assert r.json()["name"] == "Acme"

    rows = [{"scheme": "other", "number": "1", "label": "", "valid_from": None}]
    r = await client.patch("/companies/me", json={"settings": {"tax_ids": rows}}, headers=headers)
    assert r.status_code == 200
    assert (await client.get("/companies/me", headers=headers)).json()["settings"]["tax_ids"] == rows

    r = await client.post(
        "/companies/me/locations",
        json={"name": "Main", "type": "warehouse", "address": {"x": 1}, "is_default": True},
        headers=headers,
    )
    assert r.status_code == 200

    r = await client.get("/companies/me/locations", headers=headers)
    assert r.status_code == 200
    # Registration seeds "Head Office" + we added "Main" = 2 locations
    assert len(r.json()["items"]) >= 1
    names = [loc["name"] for loc in r.json()["items"]]
    assert "Main" in names


@pytest.mark.asyncio
async def test_companies_requires_auth(client):
    r = await client.get("/companies/me")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_patch_user_last_owner_guard(client):
    """Cannot demote the last active owner."""
    headers = await _headers(client)

    # Get own user id
    me = await client.get("/companies/me/users", headers=headers)
    assert me.status_code == 200
    users = me.json()["items"]
    owner = next(u for u in users if u["role"] == "owner")
    owner_id = owner["id"]

    # Demoting the only owner must fail
    r = await client.patch(f"/companies/me/users/{owner_id}", json={"role": "admin"}, headers=headers)
    assert r.status_code == 400
    assert refusal_text(r.json()["detail"]) == t("company.err_last_owner_demote")


@pytest.mark.asyncio
async def test_patch_user_demote_admin_allowed(client):
    """Can demote an admin when they are not the last owner."""
    headers = await _headers(client)

    # Invite a second user and make them admin
    import uuid as _uuid
    email2 = f"admin2-{_uuid.uuid4().hex[:8]}@test.example"
    r = await client.post("/companies/me/users", json={"email": email2, "name": "Admin2", "password": "pwvalid1", "role": "admin"}, headers=headers)
    assert r.status_code == 200
    user2_id = r.json()["id"]

    # Now demoting the second admin should succeed
    r = await client.patch(f"/companies/me/users/{user2_id}", json={"role": "operator"}, headers=headers)
    assert r.status_code == 200
    assert r.json()["ok"] is True


# ---------------------------------------------------------------------------
# Admin patch_user session rotation (section 7 test matrix, rows 20-22)
#
# When an owner/admin changes a target user's password, role, or membership
# state through PATCH /companies/me/users/{id}, that target's outstanding tokens
# must die immediately. patch_user rotating the target's nonce is workstream-2
# work; until it lands these three tests are RED by design.
# ---------------------------------------------------------------------------


async def _owner_and_target(client, session):
    """Register an owner, invite a manager target, log the target in, and return
    (owner_headers, target_user_id, target_access, target_refresh)."""
    import base64, json as _json, uuid as _uuid
    from test_helpers import clear_sessions as _clear_tracker

    reg = await client.post(
        "/auth/register",
        json={"company_name": "PatchCo", "email": f"owner-{_uuid.uuid4().hex[:8]}@example.com",
              "name": "Owner", "password": "pwvalid1"},
    )
    owner_h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    target_email = f"target-{_uuid.uuid4().hex[:8]}@example.com"
    r_new = await client.post(
        "/companies/me/users",
        json={"email": target_email, "name": "Target", "role": "manager", "password": "pw123val"},
        headers=owner_h,
    )
    assert r_new.status_code == 200
    target_id = r_new.json()["id"]
    await _clear_tracker(session)
    r_login = await client.post("/auth/login", json={"email": target_email, "password": "pw123val"})
    assert r_login.status_code == 200
    return owner_h, target_id, r_login.json()["access_token"], r_login.json()["refresh_token"]


@pytest.mark.asyncio
async def test_self_password_change_kills_own_tokens(client, session):
    """A user changing their own password via /auth/change-password kills their
    prior access and refresh. A company admin has no path to overwrite the global
    password of a user shared across tenants (password is not a UserPatch field),
    so this self-service route is the only password-change surface."""
    owner_h, target_id, access, refresh = await _owner_and_target(client, session)
    target_h = {"Authorization": f"Bearer {access}"}
    r = await client.post(
        "/auth/change-password",
        json={"current_password": "pw123val", "new_password": "brandnew1"},
        headers=target_h,
    )
    assert r.status_code == 200, r.text
    r_acc = await client.get("/auth/my-companies", headers=target_h)
    assert r_acc.status_code == 401
    r_ref = await client.post("/auth/token/refresh", json={"refresh_token": refresh})
    assert r_ref.status_code == 401


@pytest.mark.asyncio
async def test_role_change_kills_target_tokens(client, session):
    """Changing a target user's role kills the target's access and refresh."""
    owner_h, target_id, access, refresh = await _owner_and_target(client, session)
    r = await client.patch(
        f"/companies/me/users/{target_id}", json={"role": "operator"}, headers=owner_h
    )
    assert r.status_code == 200
    r_acc = await client.get("/auth/my-companies", headers={"Authorization": f"Bearer {access}"})
    assert r_acc.status_code == 401
    r_ref = await client.post("/auth/token/refresh", json={"refresh_token": refresh})
    assert r_ref.status_code == 401


@pytest.mark.asyncio
async def test_membership_deactivation_kills_target_tokens(client, session):
    """Deactivating a target user's membership kills the target's access and refresh.

    Membership deactivation already fails validation (the active-membership check),
    so access dies through that path; this asserts the same for refresh and pins the
    behavior once nonce rotation lands too."""
    owner_h, target_id, access, refresh = await _owner_and_target(client, session)
    r = await client.patch(
        f"/companies/me/users/{target_id}", json={"is_active": False}, headers=owner_h
    )
    assert r.status_code == 200
    r_acc = await client.get("/auth/my-companies", headers={"Authorization": f"Bearer {access}"})
    assert r_acc.status_code == 401
    r_ref = await client.post("/auth/token/refresh", json={"refresh_token": refresh})
    assert r_ref.status_code == 401


@pytest.mark.asyncio
async def test_demo_reseed_vertical(client):
    """POST /companies/me/demo/reseed seeds vertical-aware items."""
    headers = await _headers(client)

    r = await client.post("/companies/me/business-type", json={"vertical": "gemstones"}, headers=headers)
    assert r.status_code == 200, r.text

    r = await client.post("/companies/me/demo/reseed", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["vertical"] == "gemstones"

    # Items should now include gemstone demo items
    items = (await client.get("/items", headers=headers)).json()["items"]
    skus = {i["sku"] for i in items}
    assert "DEMO-DIA-001" in skus
    assert "DEMO-RUB-001" in skus
    assert "DEMO-JWL-001" in skus


@pytest.mark.asyncio
async def test_demo_reseed_no_vertical(client):
    """POST /companies/me/demo/reseed with no vertical seeds generic items."""
    headers = await _headers(client)

    r = await client.post("/companies/me/demo/reseed", headers=headers)
    assert r.status_code == 200
    assert r.json()["ok"] is True


@pytest.mark.asyncio
async def test_demo_reseed_full_wizard_flow(client):
    """Simulate full wizard flow: register (seeds generic), set the business type, reseed.
    DEMO-001 must be gone and gemstone items must appear."""
    headers = await _headers(client)

    # Registration seeds DEMO-001
    items = (await client.get("/items", headers=headers)).json()["items"]
    skus = {i["sku"] for i in items}
    assert "DEMO-001" in skus, "Registration should seed DEMO-001"

    # Wizard step: set the business type, which swaps the demo items
    r = await client.post("/companies/me/business-type", json={"vertical": "gemstones"}, headers=headers)
    assert r.status_code == 200, r.text

    # An explicit reseed afterwards replaces the demo items of the stored type
    r = await client.post("/companies/me/demo/reseed", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["vertical"] == "gemstones"
    assert body["replaced"] >= 1

    # DEMO-001 must be gone, gemstone items must appear
    items = (await client.get("/items", headers=headers)).json()["items"]
    skus = {i["sku"] for i in items}
    assert "DEMO-001" not in skus, "DEMO-001 should be replaced after reseed"
    assert "DEMO-DIA-001" in skus, "Diamond demo item should appear after gemstones reseed"
    assert "DEMO-JWL-001" in skus, "Jewelry demo item should appear after gemstones reseed"


@pytest.mark.asyncio
async def test_patch_user_cannot_deactivate_last_owner(client):
    headers = await _headers(client)
    users = (await client.get("/companies/me/users", headers=headers)).json()["items"]
    owner_id = next(u["id"] for u in users if u["role"] == "owner")
    r = await client.patch(
        f"/companies/me/users/{owner_id}",
        json={"is_active": False},
        headers=headers,
    )
    assert r.status_code == 400


@pytest.mark.asyncio
async def test_create_company_seeds_self_contact(client):
    """POST /companies seeds ONE self-contact typed `both` (the company is its own customer AND vendor),
    and that single record shows up in both the customer and vendor lists."""
    # Register first (to get a user with name + email)
    r = await client.post(
        "/auth/register",
        json={"company_name": "ContactSeedCo", "email": "owner@seedtest.example", "name": "Seed Owner", "password": "pwvalid1"},
    )
    assert r.status_code == 200
    orig_headers = {"Authorization": f"Bearer {r.json()['access_token']}"}

    # Create a second company for the same user
    r2 = await client.post("/companies", json={"name": "ContactSeedCo2"}, headers=orig_headers)
    assert r2.status_code == 200, r2.text
    new_headers = {"Authorization": f"Bearer {r2.json()['access_token']}"}

    # Exactly one self-contact, typed `both`, carrying the owner email.
    contacts = (await client.get("/crm/contacts", headers=new_headers)).json()["items"]
    selfs = [c for c in contacts if c.get("is_self")]
    assert len(selfs) == 1, f"Expected exactly one self-contact, got {selfs}"
    assert selfs[0]["contact_type"] == "both"
    assert selfs[0].get("email") == "owner@seedtest.example"

    # The single record appears under BOTH the customer and vendor filters.
    cust = (await client.get("/crm/contacts?contact_type=customer", headers=new_headers)).json()["items"]
    vend = (await client.get("/crm/contacts?contact_type=vendor", headers=new_headers)).json()["items"]
    assert any(c.get("is_self") for c in cust), "self-contact missing from customer list"
    assert any(c.get("is_self") for c in vend), "self-contact missing from vendor list"
    self_id = selfs[0]["id"]
    assert {c["id"] for c in cust if c.get("is_self")} == {self_id} == {c["id"] for c in vend if c.get("is_self")}


@pytest.mark.asyncio
async def test_create_company_seeds_head_office_location(client):
    """POST /companies seeds a default Head Office location for the new company."""
    r = await client.post(
        "/auth/register",
        json={"company_name": "LocSeedCo", "email": "owner@locseed.example", "name": "Loc Owner", "password": "pwvalid1"},
    )
    orig_token = r.json()["access_token"]
    orig_headers = {"Authorization": f"Bearer {orig_token}"}

    r2 = await client.post("/companies", json={"name": "LocSeedCo2"}, headers=orig_headers)
    assert r2.status_code == 200, r2.text
    new_token = r2.json()["access_token"]
    new_headers = {"Authorization": f"Bearer {new_token}"}

    locs_r = await client.get("/companies/me/locations", headers=new_headers)
    assert locs_r.status_code == 200
    locs = locs_r.json()["items"]
    names = [loc["name"] for loc in locs]
    assert "Head Office" in names, f"Expected Head Office location seeded, got: {names}"
    default_locs = [loc for loc in locs if loc.get("is_default")]
    assert default_locs, "Expected a default location to exist"


@pytest.mark.asyncio
async def test_deactivate_frees_slug_for_recreate(client):
    """Deactivating a company must free its slug so a new company with the same name can be created."""
    r = await client.post(
        "/auth/register",
        json={"company_name": "Gems Co", "email": "owner@gemsco.example", "name": "Owner", "password": "pwvalid1"},
    )
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Deactivate the company
    r2 = await client.delete("/companies/me", headers=headers)
    assert r2.status_code == 200, r2.text

    # Create a new company with the same name - must succeed (slug freed)
    r3 = await client.post("/companies", json={"name": "Gems Co"}, headers=headers)
    assert r3.status_code == 200, f"Expected 200 after deactivation freed slug, got {r3.status_code}: {r3.text}"

    # Verify the new company is active
    new_token = r3.json()["access_token"]
    r4 = await client.get("/companies/me", headers={"Authorization": f"Bearer {new_token}"})
    assert r4.json()["name"] == "Gems Co"


@pytest.mark.asyncio
async def test_reactivate_restores_slug(client):
    """Reactivating a company must strip the -deactivated-{ts} suffix from the slug."""
    r = await client.post(
        "/auth/register",
        json={"company_name": "SlugTest Co", "email": "owner@slugtest.example", "name": "Owner", "password": "pwvalid1"},
    )
    assert r.status_code == 200, r.text
    token = r.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    r2 = await client.get("/companies/me", headers=headers)
    original_slug = r2.json()["slug"]

    # Deactivate - slug gains suffix
    await client.delete("/companies/me", headers=headers)

    # Reactivate - slug should be restored
    r3 = await client.post("/companies/me/reactivate", headers=headers)
    assert r3.status_code == 200, r3.text

    r4 = await client.get("/companies/me", headers=headers)
    assert r4.json()["slug"] == original_slug, (
        f"Expected slug restored to '{original_slug}', got '{r4.json()['slug']}'"
    )


@pytest.mark.asyncio
async def test_create_company_token_has_owner_role_and_email(client):
    """POST /companies must return a JWT with role=owner and email set.

    Bug: create_access_token was called with role='admin' and no email,
    causing the logout button and danger zone to disappear after creating
    a company via the deactivation flow.
    """
    import base64
    import json as _json

    r = await client.post(
        "/auth/register",
        json={"company_name": "TokenTest", "email": "token@test.example", "name": "Tester", "password": "pwvalid1"},
    )
    assert r.status_code == 200, r.text
    orig_token = r.json()["access_token"]

    r2 = await client.post(
        "/companies",
        json={"name": "Second Co"},
        headers={"Authorization": f"Bearer {orig_token}"},
    )
    assert r2.status_code == 200, r2.text
    new_token = r2.json()["access_token"]

    payload_b64 = new_token.split(".")[1]
    claims = _json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))

    assert claims.get("role") == "owner", f"Expected role=owner, got {claims.get('role')!r}"
    assert claims.get("email") == "token@test.example", f"Expected email in token, got {claims.get('email')!r}"


# ── Category CRUD ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_create_category_success(client):
    headers = await _headers(client)
    r = await client.post("/companies/me/categories", json={"name": "Gold Rings"}, headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["ok"] is True
    assert data["key"] == "gold_rings"
    # Verify it's in settings
    r2 = await client.get("/companies/me/company-category-schemas", headers=headers)
    assert "gold_rings" in r2.json()


@pytest.mark.asyncio
async def test_create_category_duplicate_409(client):
    headers = await _headers(client)
    await client.post("/companies/me/categories", json={"name": "Gold Rings"}, headers=headers)
    r = await client.post("/companies/me/categories", json={"name": "Gold Rings"}, headers=headers)
    assert r.status_code == 409


@pytest.mark.asyncio
async def test_rename_category_updates_items(client):
    """Rename must update category key in category_schemas AND in all item projections."""
    headers = await _headers(client)
    # Create category
    await client.post("/companies/me/categories", json={"name": "Old Name"}, headers=headers)
    # Create item referencing that category
    r = await client.post(
        "/items",
        json={"name": "Test Item", "quantity": 1, "sell_by": "piece", "category": "old_name", "sku": "RENAME-TEST-001"},
        headers=headers,
    )
    assert r.status_code in (200, 201), r.text
    item_id = r.json()["id"]
    # Rename
    r2 = await client.patch(
        "/companies/me/categories/old_name",
        json={"name": "New Name"},
        headers=headers,
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["ok"] is True
    assert r2.json()["items_updated"] >= 1
    # Verify schema key updated
    schemas = (await client.get("/companies/me/company-category-schemas", headers=headers)).json()
    assert "new_name" in schemas
    assert "old_name" not in schemas
    # Verify item projection updated
    r3 = await client.get(f"/items/{item_id}", headers=headers)
    assert r3.json().get("category") == "new_name"


@pytest.mark.asyncio
async def test_delete_category_with_items_409(client):
    headers = await _headers(client)
    await client.post("/companies/me/categories", json={"name": "Gems"}, headers=headers)
    await client.post(
        "/items",
        json={"name": "Ruby", "quantity": 1, "sell_by": "piece", "category": "gems", "sku": "DELETE-TEST-001"},
        headers=headers,
    )
    r = await client.delete("/companies/me/categories/gems", headers=headers)
    assert r.status_code == 409
    assert r.json()["detail"]["item_count"] >= 1


@pytest.mark.asyncio
async def test_delete_category_empty_ok(client):
    headers = await _headers(client)
    await client.post("/companies/me/categories", json={"name": "Empty Cat"}, headers=headers)
    r = await client.delete("/companies/me/categories/empty_cat", headers=headers)
    assert r.status_code == 200
    assert r.json()["ok"] is True
    schemas = (await client.get("/companies/me/company-category-schemas", headers=headers)).json()
    assert "empty_cat" not in schemas


@pytest.mark.asyncio
async def test_create_category_stores_display_name(client):
    headers = await _headers(client)
    r = await client.post("/companies/me/categories", json={"name": "My Gems"}, headers=headers)
    assert r.status_code == 200
    dn = (await client.get("/companies/me/category-display-names", headers=headers)).json()
    assert dn.get("my_gems") == "My Gems"


@pytest.mark.asyncio
async def test_delete_category_removes_display_name(client):
    headers = await _headers(client)
    await client.post("/companies/me/categories", json={"name": "Delete Me"}, headers=headers)
    await client.delete("/companies/me/categories/delete_me", headers=headers)
    dn = (await client.get("/companies/me/category-display-names", headers=headers)).json()
    assert "delete_me" not in dn


@pytest.mark.asyncio
async def test_rename_category_updates_display_name(client):
    headers = await _headers(client)
    await client.post("/companies/me/categories", json={"name": "Before Rename"}, headers=headers)
    await client.patch("/companies/me/categories/before_rename", json={"name": "After Rename"}, headers=headers)
    dn = (await client.get("/companies/me/category-display-names", headers=headers)).json()
    assert dn.get("after_rename") == "After Rename"
    assert "before_rename" not in dn

@pytest.mark.asyncio
async def test_company_settings_reject_invalid_timezone(client):
    headers = await _headers(client)
    r = await client.patch(
        "/companies/me",
        json={"settings": {"timezone": "Synthetic/Invalid"}},
        headers=headers,
    )
    assert r.status_code == 422, r.text
    me = await client.get("/companies/me", headers=headers)
    assert me.status_code == 200
    assert (me.json().get("settings") or {}).get("timezone") != "Synthetic/Invalid"

