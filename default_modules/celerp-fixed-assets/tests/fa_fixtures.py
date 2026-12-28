# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: MIT
"""Test support for the fixed assets module: a started demo company and the calls tests make."""
from __future__ import annotations

import functools
import re
import sys
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

API = "/fixed-assets/api"
ZZ = Path(__file__).resolve().parent / "fixtures" / "celerp_l10n_zz"


def admit_zz(monkeypatch):
    """The test-only country module ZZ, admitted, registered and listed as loaded as the
    module loader does for a module that is not Celerp's own, for as long as the caller's
    fixture lasts."""
    from celerp.modules import loader, slots
    from celerp.modules.loader import _check_slot_contracts, _register_locales, _runtime_keys, read_manifest

    if str(ZZ.parent) not in sys.path:
        sys.path.insert(0, str(ZZ.parent))
    manifest = read_manifest(ZZ)
    _check_slot_contracts(ZZ, manifest["slots"], first_party=False)
    _register_locales(ZZ.name, ZZ, manifest)
    monkeypatch.setattr(loader, "_loaded", [*loader._loaded, manifest])
    for item in manifest["slots"]["fixed_asset_rules"]:
        slots.register("fixed_asset_rules", {**item, **_runtime_keys(ZZ.name, False)})
    yield ZZ
    slots.unregister_module(ZZ.name)


@functools.cache
def _agent_tools() -> dict[str, dict]:
    """The assistant's tools for this module's routes, compiled as the live assistant compiles
    them (the test app wires the routes without loading the module)."""
    from unittest.mock import patch

    from celerp.ai import tools as ai_tools
    from celerp.main import app

    manifest = {"name": "celerp-fixed-assets", "api_routes": "celerp_fixed_assets.routes", "first_party": True}
    with patch.object(ai_tools, "loaded_modules", lambda: [manifest]):
        return ai_tools.compile_agent_capabilities(app, {})


def _agent_change(path: str) -> tuple[dict, dict]:
    """The change tool that answers a POST to ``path`` and the path values it fills."""
    answers = []
    for cap in _agent_tools().values():
        if cap["method"] != "POST" or not cap["requires_confirmation"]:
            continue
        pattern = re.sub(r"\\\{(\w+)\\\}", r"(?P<\1>[^/]+)", re.escape(cap["path"]))
        found = re.fullmatch(pattern, f"{API}{path}")
        if found:
            answers.append((cap, found.groupdict()))
    assert len(answers) == 1, f"POST {path} is answered by {len(answers)} assistant changes"
    return answers[0]


class FA:
    """A started demo company and the calls its tests make through the real routes."""

    def __init__(self, client, session, auth):
        self.client, self.session, self.auth = client, session, auth
        self.h = auth["headers"]

    async def get(self, path: str, **params):
        return await self.client.get(f"{API}{path}", headers=self.h, params=params)

    async def post(self, path: str, body: dict | None = None, headers=None):
        return await self.client.post(f"{API}{path}", headers=headers or self.h, json=body or {})

    async def patch(self, path: str, body: dict, headers=None):
        return await self.client.patch(f"{API}{path}", headers=headers or self.h, json=body)

    async def page(self, path: str, headers=None, **params):
        """A UI page as this company's owner (or the member ``headers`` sign in as) sees it, the
        UI talking to the API in process."""
        return await self._ui("GET", path, headers=headers, params=params)

    async def submit(self, path: str, data: dict):
        """A UI form post as this company's owner sends it."""
        return await self._ui("POST", path, data=data)

    @staticmethod
    def bridge():
        """Every UI client into the API (interactive and file transfers), answered by the API in this process."""
        from unittest.mock import patch

        from httpx import ASGITransport, AsyncClient

        from celerp.main import app

        def bridged(tok=None, *, timeout=10.0, follow_redirects=True, bulk=False, headers=None):
            auth = {"Authorization": f"Bearer {tok}"} if tok else {}
            return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                               headers={**auth, **(headers or {})}, follow_redirects=follow_redirects)

        return patch("ui.api_client._local_client", bridged)

    async def _ui(self, method: str, path: str, headers=None, **kwargs):
        from httpx import ASGITransport, AsyncClient

        from ui.app import app as ui_app

        token = (headers or self.h)["Authorization"].removeprefix("Bearer ")
        with self.bridge():
            async with AsyncClient(transport=ASGITransport(app=ui_app), base_url="http://ui",
                                   cookies={"celerp_token": token}) as ui:
                return await ui.request(method, path, **kwargs)

    async def ok(self, response, status: int = 200) -> dict:
        assert response.status_code == status, response.text
        return response.json()

    async def intake(self) -> list[dict]:
        return (await self.ok(await self.get("/intake")))["items"]

    async def line(self, description: str) -> dict:
        found = [i for i in await self.intake() if description in i["description"]]
        assert len(found) == 1, (description, await self.intake())
        return found[0]

    async def classes(self) -> dict[str, dict]:
        return {c["name"]: c for c in (await self.ok(await self.get("/classes")))["items"]}

    async def operate(self, path: str, body: dict, *, key: str, headers=None) -> dict:
        """Review, then confirm what the review showed, as the assistant does it: the change's
        review tool, then the change with the fingerprint the review returned. ``key`` is the
        change's tool call, so one key is one change and a repeat answers the first."""
        from celerp.ai import tools as ai_tools
        from celerp.main import app

        change, path_values = _agent_change(path)
        review = _agent_tools()[change["name"] + "_preview"]
        auth = (headers or self.h)["Authorization"]

        async def call(cap: dict, body: dict, call_id: str) -> dict:
            args = {"path": path_values, "body": body} if path_values else {"body": body}
            done = await ai_tools.execute_agent_capability(app, auth, cap, args, call_id)
            assert done["ok"], done
            return done["data"]

        seen = await call(review, body, f"{key}:review")
        return await call(change, {**body, "fingerprint": seen["fingerprint"]}, key)

    async def register(self, source: str, *, key: str = "reg-1", class_name: str = "Vehicles", **body) -> dict:
        cls = (await self.classes())[class_name]
        return await self.operate("/register", {"source": source, "class_id": cls["id"], **body}, key=key)

    async def asset(self, asset_id: str) -> dict:
        return await self.ok(await self.get(f"/assets/{asset_id}"))

    async def today(self) -> date:
        """Today for the company, in its business timezone."""
        return date.fromisoformat((await self.ok(await self.get("/setup")))["today"])

    async def buyer(self) -> str:
        """A contact of the company to sell an asset to."""
        return (await self.ok(await self.client.get("/crm/contacts", headers=self.h, params={"limit": 1})))["items"][0]["id"]

    async def state(self, entity_id: str) -> dict | None:
        from celerp.models.projections import Projection

        self.session.expire_all()
        row = await self.session.get(Projection, {"company_id": self.auth["company_id"], "entity_id": entity_id})
        return row.state if row is not None else None

    async def entities(self, entity_type: str) -> list[dict]:
        from celerp.models.projections import Projection

        self.session.expire_all()
        rows = (await self.session.execute(select(Projection).where(
            Projection.company_id == self.auth["company_id"], Projection.entity_type == entity_type))).scalars()
        return [{"entity_id": r.entity_id, **r.state} for r in rows]

    async def balance(self, code: str) -> Decimal:
        """Debit minus credit on ``code`` across posted journals."""
        total = Decimal(0)
        for je in await self.entities("journal_entry"):
            if je.get("status") != "posted":
                continue
            for e in je.get("entries") or []:
                if e.get("account") == code:
                    total += Decimal(str(e.get("debit") or 0)) - Decimal(str(e.get("credit") or 0))
        return total

    async def module_journals(self) -> list[dict]:
        return [je for je in await self.entities("journal_entry")
                if je["entity_id"].startswith("je:mod:celerp-fixed-assets:")]

    async def journal(self, ts: str, entries: list[dict]) -> str:
        """Post a manual journal; returns its id."""
        r = await self.client.post("/accounting/journal-entries", headers=self.h, json={
            "ts": ts, "memo": "Manual", "idempotency_token": str(uuid.uuid4()), "entries": entries})
        assert r.status_code == 200, r.text
        return r.json()["je_id"]

    async def role_headers(self, role: str) -> dict:
        """Headers of a new member of this company holding ``role``."""
        return (await self.member(role))[1]

    async def member(self, role: str) -> tuple[uuid.UUID, dict]:
        """A new member of this company holding ``role``: their user id and headers."""
        from celerp.models.accounting import UserCompany
        from celerp.models.company import User
        from test_helpers import make_authed_token

        await self.session.commit()  # the member joins in a transaction of its own, as an invitation does
        uid = uuid.uuid4()
        self.session.add(User(id=uid, email=f"{role}-{uid.hex[:8]}@test.co", name=role.title(), auth_hash="x",
                              is_active=True))
        await self.session.flush()
        self.session.add(UserCompany(id=uuid.uuid4(), user_id=uid, company_id=self.auth["company_id"], role=role,
                                     is_active=True))
        await self.session.commit()
        token = await make_authed_token(self.session, str(uid), str(self.auth["company_id"]), role)
        return uid, {"Authorization": f"Bearer {token}"}

    async def fold_matches(self, asset_id: str) -> None:
        """The asset's financial state equals the fold of its movements."""
        from celerp_fixed_assets.projections import fold_movements

        state = await self.state(asset_id)
        movements = [m for m in await self.entities("fa_movement") if m["asset_id"] == asset_id]
        folded = fold_movements(movements)
        for key in ("cost", "accumulated_depreciation", "accumulated_impairment", "revaluation_surplus", "quantity"):
            assert Decimal(str(state[key])) == Decimal(str(folded[key])), (key, state, folded)

    async def charges_apart(self, asset_id: str) -> list[str]:
        """The asset's movements by operation, after checking depreciation is charged only by
        movements of its own (a run, or the catch-up an operation brings up to date first)."""
        moves = sorted((m for m in await self.entities("fa_movement") if m["asset_id"] == asset_id),
                       key=lambda m: int(m["entity_id"].rsplit(":", 1)[1]))
        for m in moves:
            if m["operation"] in ("run", "depreciation"):
                continue
            assert not m.get("periods"), m
        return [m["operation"] for m in moves]


async def demo_owner(client) -> dict:
    """A company signed up the way a user signs up, with its owner's headers."""
    r = await client.post("/auth/register", json={
        "company_name": "Demo Co", "email": f"fa-{uuid.uuid4().hex[:8]}@test.example",
        "name": "Owner", "password": "pwvalid1"})
    assert r.status_code == 200, r.text
    headers = {"Authorization": f"Bearer {r.json()['access_token']}"}
    me = (await client.get("/companies/me", headers=headers)).json()
    return {"headers": headers, "company_id": uuid.UUID(me["id"])}


async def start_demo(client, session, currency: str | None = None) -> FA:
    """A demo company carrying its asset bills, started and managed
    from the first period the setup suggests. ``currency`` is the books' currency, set
    before the demo records are imported (it is fixed once the company has postings)."""
    fa = FA(client, session, await demo_owner(client))
    if currency is not None:
        await fa.ok(await client.patch("/companies/me/books", headers=fa.h, json={"currency": currency}))
    r = await client.post("/companies/me/demo/reseed", headers=fa.h)
    assert r.status_code == 200, r.text
    await fa.ok(await fa.post("/start"))
    suggested = (await fa.ok(await fa.get("/setup")))["first_period"]["suggested"]
    await fa.ok(await fa.patch("/settings", {"first_managed_period": suggested}))
    return fa


async def assert_contributions_resolve(session, company_id) -> int:
    """Every fixed-asset contribution names the journal line as it was persisted: the line it
    numbers (money.line_parts: every part it is stored as; a bill's document line: the lines
    carrying it), followed through Change fund's reposts, exists, carries the asset's fund and at
    least the contributed amount, and, on a journal the module posts itself, lies on a cost or
    accumulated depreciation account of an asset class, never an expense or offset leg.
    Returns how many contributions were checked."""
    from celerp.models.projections import Projection
    from celerp.services.auto_je import current_entry
    from celerp.services.money import line_parts, money_total, to_decimal

    session.expire_all()
    rows = {r.entity_id: r for r in (await session.execute(select(Projection).where(
        Projection.company_id == company_id,
        Projection.entity_type.in_(("fa_asset", "fa_class", "fa_movement", "journal_entry"))))).scalars()}
    carrying = {(r.state or {}).get(k) for r in rows.values() if r.entity_type == "fa_class"
                for k in ("asset_account", "accumulated_depreciation_account")} - {None}
    wrong, checked = [], 0
    for mv in (r for r in rows.values() if r.entity_type == "fa_movement"):
        asset = (rows.get((mv.state or {}).get("asset_id")) or Projection(state={})).state or {}
        for c in (mv.state or {}).get("contributions") or []:
            if not c.get("journal_id"):
                continue
            je = rows.get(await current_entry(session, company_id, c["journal_id"]))
            if je is None or (je.state or {}).get("status") != "posted":
                continue
            checked += 1
            entries = je.state.get("entries") or []
            n = int(c["line_index"])
            # A bill's line is named by its document line, which the entry's lines carry.
            bill = je.entity_id.startswith("je:auto:") and je.entity_id.split(":fund:")[0].endswith(":bill")
            parts = [e for e in entries if n + 1 in (e.get("source_lines") or ()) and e.get("account") in carrying] \
                if bill else [entries[k] for k in line_parts(entries, n)]
            line = parts[0] if parts else None
            held = max(money_total(p.get(s) for p in parts) for s in ("debit", "credit")) if parts else None
            own = je.entity_id.startswith("je:mod:celerp-fixed-assets:")
            if (line is None or held < abs(to_decimal(c.get("amount") or 0))
                    or (asset.get("fund_id") and line.get("fund_id") != asset["fund_id"])
                    or (own and line.get("account") not in carrying)):
                wrong.append((mv.entity_id, c, parts))
    assert not wrong, f"contributions that do not name their persisted line: {wrong}"
    return checked
