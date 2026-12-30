# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""The in-app checkout route every subscribe and top-up button points at, and the way
from Web Access to an existing subscription.

The page runs in the UI process and the Connect credential belongs to the API process,
so these tests join the real UI to the real API and stand in only for the relay, over
HTTP. The credential is where a separate process finds it, in the saved configuration,
never in the settings the UI process holds.
"""

from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

os.environ.setdefault("ALLOW_INSECURE_JWT", "true")

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from celerp.config import persist_cloud_settings, settings
from celerp.gateway import state as gw_state
from celerp.main import app as api_app
from test_helpers import invite_user
from ui.assets import static_url
from ui.i18n import t

API_KEY = "saved-credential"
PORTAL = "https://billing.example/portal"
INSTANCE = "7b0c1f7e-5c1c-4a56-9d0c-0a5b0f6f1a11"


class Relay:
    """The relay's answers these pages need: a bearer for the saved credential, and for the
    bearer a single-use handoff token or the address of the billing portal."""

    def __init__(self) -> None:
        self.purposes: list[str] = []
        self.mint_status = 200
        self.portal_status = 200
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                status, answer = 404, {}
                if self.path == "/auth/token":
                    known = body == {"api_key": API_KEY}
                    status = 200 if known else 401
                    answer = {"access_token": "bearer", "instance_id": INSTANCE} if known else {}
                elif self.path == "/billing/checkout-handoff":
                    allowed = self.headers["Authorization"] == "Bearer bearer"
                    status = relay.mint_status if allowed else 401
                    relay.purposes.append(body["purpose"])
                    answer = {"handoff_token": f"ht_{body['purpose']}"} if status == 200 else {}
                elif self.path == "/billing/portal":
                    status = relay.portal_status
                    answer = {"portal_url": PORTAL} if status == 200 else {}
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def relay(tmp_path, monkeypatch):
    monkeypatch.setenv("CELERP_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setattr(settings, "gateway_token", "")
    monkeypatch.setattr(settings, "gateway_instance_id", "")
    monkeypatch.setattr(settings, "activation_verifier", "")
    monkeypatch.setattr(gw_state, "_commercial_context", {})
    stand_in = Relay()
    monkeypatch.setattr(settings, "gateway_http_url", stand_in.url)
    yield stand_in
    stand_in.stop()


@pytest.fixture
def account(relay):
    """This installation has a Celerp account, saved by the API process."""
    persist_cloud_settings(token=API_KEY, instance_id=INSTANCE)


@pytest_asyncio.fixture
async def visitor(client, relay, monkeypatch):
    """The UI with nobody signed in, its API calls answered by the real API. Redirects
    are not followed, so each test reads where the browser is sent."""
    from ui.app import app as ui_app
    monkeypatch.setattr("ui.api_client._get_transport", lambda: ASGITransport(app=api_app))
    async with AsyncClient(transport=ASGITransport(app=ui_app),
                           base_url="http://ui", follow_redirects=False) as c:
        yield c


@pytest_asyncio.fixture
async def ui(visitor, client):
    """The same UI, with the installation owner signed in."""
    reg = await client.post("/auth/register", json={
        "company_name": "Checkout Co", "email": "owner@example.com", "name": "Owner", "password": "pwvalid1"})
    assert reg.status_code == 200, reg.text
    visitor.cookies.set("celerp_token", reg.json()["access_token"])
    return visitor


def _landing(response) -> tuple[str, dict]:
    """The page a redirect opens and its query."""
    assert response.status_code == 302, response.text[:500]
    url = urlsplit(response.headers["location"])
    return f"{url.scheme}://{url.netloc}{url.path}", {k: v[0] for k, v in parse_qs(url.query).items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("query, opens, purpose, plan", [
    ("intent=subscribe&sku=cloud", "https://celerp.com/subscribe", "subscribe", "cloud"),
    ("intent=subscribe&sku=ai", "https://celerp.com/subscribe", "subscribe", "ai"),
    ("intent=topup&sku=ai", "https://celerp.com/subscribe/topup", "topup", None),
])
async def test_an_account_reaches_its_own_checkout(ui, relay, account, query, opens, purpose, plan):
    """An installation with an account, free or paid, opens the checkout for that account:
    its id with a single-use token for the right purpose, and no credential in the address."""
    r = await ui.get(f"/commercial/checkout?{query}")
    landed, params = _landing(r)
    assert landed == opens
    assert params["instance_id"] == INSTANCE
    assert params["handoff_token"] == f"ht_{purpose}"
    assert params.get("plan") == plan
    assert relay.purposes == [purpose]
    assert "bearer" not in r.headers["location"]
    assert API_KEY not in r.headers["location"]


@pytest.mark.asyncio
@pytest.mark.parametrize("query, plan", [
    ("intent=subscribe&sku=cloud", "cloud"),
    ("intent=subscribe&sku=ai", "ai"),
    ("intent=subscribe", "cloud"),
    ("intent=topup&sku=ai", "ai"),
])
async def test_no_account_yet_reaches_the_public_checkout(ui, relay, query, plan):
    """With no account there is nothing to top up or attach the purchase to: the public
    subscribe page opens on the plan, naming no installation, which that page would refuse
    without a token."""
    landed, params = _landing(await ui.get(f"/commercial/checkout?{query}"))
    assert landed == "https://celerp.com/subscribe"
    assert params["plan"] == plan
    assert "instance_id" not in params and "handoff_token" not in params
    assert relay.purposes == []


def _links(html: str) -> list[str]:
    from bs4 import BeautifulSoup
    return [a["href"] for a in BeautifulSoup(html, "html.parser").select(".auth-card a[href]")]


@pytest.mark.asyncio
async def test_unreachable_relay_says_so_and_still_offers_a_way_to_buy(ui, relay, account, monkeypatch):
    """The page says the online service did not answer, in the reader's language, and
    leaves three ways on: the same checkout again, the public one, and back to Celerp."""
    monkeypatch.setattr(settings, "gateway_http_url", "http://127.0.0.1:9")
    ui.cookies.set("celerp_lang", "es")
    r = await ui.get("/commercial/checkout?intent=subscribe&sku=ai")
    assert r.status_code == 200
    assert 'class="auth-card"' in r.text and static_url("app.css") in r.text
    assert t("commercial.checkout_unavailable_title", "es") in r.text
    assert t("error.relay_unreachable", "es") in r.text
    retry, buy, back = _links(r.text)
    assert retry == "/commercial/checkout?intent=subscribe&sku=ai"
    assert buy.startswith("https://celerp.com/subscribe?") and "plan=ai" in buy
    assert "instance_id" not in buy
    assert back == "/settings/cloud"


@pytest.mark.asyncio
async def test_a_failed_checkout_names_the_control_a_free_account_sees(ui, relay, account, monkeypatch):
    """The page tells a buyer which control links the plan afterwards, by the name Web Access
    shows a Free account."""
    relay.mint_status = 503
    failed = await ui.get("/commercial/checkout?intent=subscribe&sku=cloud")
    named = t("btn.link_subscription", "en")
    assert named in failed.text
    _connection(monkeypatch, tier="free", token_bound=True, known=True, entitled=False)
    page = await ui.get("/settings/cloud")
    assert "Free account" in page.text
    assert named in page.text


@pytest.mark.asyncio
async def test_a_failed_top_up_offers_no_second_subscription(ui, relay, account):
    """Credits go to an existing plan, so a failed top-up offers another try and never the
    public subscribe page, where the customer would pay for a second plan."""
    relay.mint_status = 503
    r = await ui.get("/commercial/checkout?intent=topup&sku=ai")
    assert r.status_code == 200
    assert t("commercial.checkout_unavailable_body", "en") in r.text
    assert _links(r.text) == ["/commercial/checkout?intent=topup&sku=ai", "/settings/cloud"]


@pytest.mark.asyncio
@pytest.mark.parametrize("implementation, destination", [
    ({"partner_id": "p-1", "display_name": "Partner Co"}, "https://celerp.com/enterprise"),
    ({"partner_id": "p-1", "display_name": "Partner Co", "support_url": "https://partner.example/subscribe/help"},
     "https://partner.example/subscribe/help"),
])
async def test_a_partner_managed_install_never_opens_a_direct_checkout(
        ui, relay, account, implementation, destination):
    """A partner sells the plan: the button opens the partner's page, even one whose address
    contains "/subscribe", or Celerp Enterprise when there is none. No token is asked for."""
    assert gw_state.apply_commercial_context({
        "version": 1, "schema_version": 1, "commercial_mode": "partner_managed",
        "implementation": implementation}) == "applied"
    landed, params = _landing(await ui.get("/commercial/checkout?intent=subscribe&sku=cloud"))
    assert landed == destination
    assert "handoff_token" not in params
    assert relay.purposes == []


@pytest.mark.asyncio
async def test_a_plan_that_passes_to_a_partner_meanwhile_opens_without_a_token(ui, relay, account, monkeypatch):
    """The plan becomes the partner's to sell while the token is asked for: the partner's page
    opens, and its address carries no token."""
    from ui import api_client
    ask = api_client.get_checkout_handoff

    async def _then_partner(*args):
        answer = await ask(*args)
        assert gw_state.apply_commercial_context({
            "version": 1, "schema_version": 1, "commercial_mode": "partner_managed",
            "implementation": {"partner_id": "p-1", "display_name": "Partner Co",
                               "support_url": "https://partner.example/help"}}) == "applied"
        return answer

    monkeypatch.setattr(api_client, "get_checkout_handoff", _then_partner)
    landed, params = _landing(await ui.get("/commercial/checkout?intent=subscribe&sku=cloud"))
    assert landed == "https://partner.example/help"
    assert params == {}


@pytest.mark.asyncio
async def test_commercial_checkout_requires_auth(visitor, relay, account):
    """No app session goes to /login and asks the relay for nothing."""
    r = await visitor.get("/commercial/checkout?intent=subscribe&sku=cloud")
    assert r.status_code == 302
    assert r.headers["location"].startswith("/login")
    assert relay.purposes == []


@pytest.mark.asyncio
async def test_a_checkout_token_is_for_the_installation_owner(client, session, ui, relay, account):
    """A company admin who does not own the installation gets no token."""
    owner = {"Authorization": f"Bearer {ui.cookies.get('celerp_token')}"}
    admin = await invite_user(client, session, owner, "co-admin@example.com", "admin")
    r = await client.post("/settings/cloud/checkout-handoff", json={"purpose": "subscribe"},
                          headers={"Authorization": f"Bearer {admin}"})
    assert r.status_code == 403
    assert relay.purposes == []


async def _sign_in_as(client, session, ui, role: str) -> None:
    owner = {"Authorization": f"Bearer {ui.cookies.get('celerp_token')}"}
    ui.cookies.set("celerp_token", await invite_user(client, session, owner, f"{role}@example.com", role))


@pytest.mark.asyncio
@pytest.mark.parametrize("has_account", [False, True])
@pytest.mark.parametrize("role", ["admin", "operator"])
async def test_someone_else_learns_who_links_the_plan_and_can_go_on(
        client, session, ui, relay, role, has_account):
    """Before any payment the page says the installation owner links the plan, then offers the
    public checkout, which names no installation, and the way back. No token is asked for."""
    if has_account:
        persist_cloud_settings(token=API_KEY, instance_id=INSTANCE)
    await _sign_in_as(client, session, ui, role)
    r = await ui.get("/commercial/checkout?intent=subscribe&sku=ai")
    assert r.status_code == 200
    assert 'class="auth-card"' in r.text and static_url("app.css") in r.text
    assert t("commercial.owner_links_plan", "en") in r.text
    buy, back = _links(r.text)
    assert buy.startswith("https://celerp.com/subscribe?") and "plan=ai" in buy
    assert "instance_id" not in buy
    assert back == "/"
    assert relay.purposes == []


@pytest.mark.asyncio
async def test_someone_else_is_offered_no_second_plan_for_a_top_up(client, session, ui, relay, account):
    """Credits belong to the plan the installation has, so only its owner buys them."""
    await _sign_in_as(client, session, ui, "admin")
    r = await ui.get("/commercial/checkout?intent=topup&sku=ai")
    assert r.status_code == 200
    assert t("commercial.owner_buys_credits", "en") in r.text
    assert _links(r.text) == ["/"]
    assert relay.purposes == []


@pytest.mark.asyncio
async def test_no_answer_from_celerp_is_never_read_as_not_the_owner(ui, relay, monkeypatch):
    """When the ownership check itself fails, the owner gets the failed-checkout page."""
    def down(request):
        raise httpx.ConnectError("down", request=request)
    monkeypatch.setattr("ui.api_client._get_transport", lambda: httpx.MockTransport(down))
    r = await ui.get("/commercial/checkout?intent=subscribe&sku=cloud")
    assert r.status_code == 200
    assert t("commercial.checkout_unavailable_title", "en") in r.text
    assert "installation owner" not in r.text
    assert _links(r.text)[0] == "/commercial/checkout?intent=subscribe&sku=cloud"


def _connection(monkeypatch, status="inactive", tier="", disconnected=False, token_bound=False,
                known=False, entitled=None) -> None:
    """Web Access reads this connection state."""
    async def state(token):
        return status, "", tier, disconnected, token_bound, known, entitled
    monkeypatch.setattr("ui.routes.settings_cloud._relay_state", state)


_CONNECTIONS = {
    "active": dict(status="active", tier="cloud", known=True, entitled=True),
    "active, plan unknown": dict(status="active"),
    "connecting": dict(status="connecting", tier="cloud", known=True, entitled=True),
    "error": dict(status="error", tier="cloud", known=True, entitled=True),
    "error, plan unknown": dict(status="error"),
    "terms pending": dict(status="tos_required"),
    "linked elsewhere": dict(status="active_elsewhere", known=True, entitled=False),
    "starting": dict(tier="cloud", known=True, entitled=True),
    "lapsed": dict(tier="cloud", known=True, entitled=False),
    "free": dict(tier="free", known=True, entitled=False),
    "not answering": dict(),
    "disconnected": dict(disconnected=True),
}


def _billing_links(html: str) -> int:
    from bs4 import BeautifulSoup
    return len(BeautifulSoup(html, "html.parser").select('a[href="/settings/billing-portal"]'))


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", _CONNECTIONS)
async def test_the_owner_of_an_account_can_always_manage_the_subscription(ui, relay, monkeypatch, connection):
    """Who is billed does not change with the connection, so neither does the link. It goes to
    the installation owner of a saved account that Celerp bills, and to nobody else."""
    _connection(monkeypatch, **_CONNECTIONS[connection], token_bound=True)
    assert _billing_links((await ui.get("/settings/cloud")).text) == 1
    # The card that a waiting connection reloads on its own carries no second link.
    card = await ui.get("/settings/cloud-relay-tab")
    assert card.status_code == 200 and _billing_links(card.text) == 0

    async def not_owner(token):
        return False
    with monkeypatch.context() as other:
        other.setattr("ui.api_client.installation_owner", not_owner)
        assert _billing_links((await ui.get("/settings/cloud")).text) == 0

    assert gw_state.apply_commercial_context({
        "version": 1, "schema_version": 1, "commercial_mode": "partner_managed",
        "implementation": {"partner_id": "p-1", "display_name": "Partner Co"}}) == "applied"
    assert _billing_links((await ui.get("/settings/cloud")).text) == 0


@pytest.mark.asyncio
async def test_no_account_has_no_subscription_to_manage(ui, relay):
    assert _billing_links((await ui.get("/settings/cloud")).text) == 0


@pytest.mark.asyncio
async def test_the_subscription_can_be_managed_after_disconnecting(ui, relay, account):
    """Disconnecting replaces the connection card only, and billing still opens."""
    card = await ui.post("/settings/cloud-disconnect")
    assert 'id="cloud-relay-tab"' in card.text
    page = await ui.get("/settings/cloud")
    from bs4 import BeautifulSoup
    link = BeautifulSoup(page.text, "html.parser").select_one('a[href="/settings/billing-portal"]')
    assert link and not link.find_parent(id="cloud-relay-tab")
    r = await ui.get("/settings/billing-portal")
    assert (r.status_code, r.headers["location"]) == (302, PORTAL)


@pytest.mark.asyncio
@pytest.mark.parametrize("status, says", [
    (404, "error.no_subscription"), (503, "error.billing_portal_failed")])
async def test_billing_that_cannot_open_says_why_and_leads_back(ui, relay, account, status, says):
    """An account with no subscription is told so, not that something failed."""
    relay.portal_status = status
    r = await ui.get("/settings/billing-portal")
    assert r.status_code == 200
    from bs4 import BeautifulSoup
    content = BeautifulSoup(r.text, "html.parser").select_one(".billing-unavailable")
    assert t(says, "en") in content.get_text()
    assert [a["href"] for a in content.select("a[href]")] == ["/settings/cloud"]
