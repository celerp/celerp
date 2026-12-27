# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Every e-invoice states the seller's and the buyer's postal address with its country code (EN 16931
BR-08 to BR-11) and why each allowance and charge is made (BR-33, BR-38, BR-42), from the addresses
the printed invoice shows; a country nobody stated is asked for, never guessed."""
from __future__ import annotations

import xml.etree.ElementTree as ET

import pytest

from celerp.exchange import cii, ubl
from celerp.output.document_context import postal_address
from celerp.tax_regimes import country_code
from tax_money_support import doc, finalized, line, ok
from test_l10n_country_update import _apply_country
from test_seed_demo import _token, seed_demo

READERS = {"ubl": ubl.read, "cii": cii.read}
SELLER = {"line1": "Calle Mayor 1", "city": "Madrid", "postal_code": "28013", "country": "Spain"}
BUYER = {"line1": "10 Rue de Rivoli", "line2": "Batiment B", "city": "Paris", "state": "Ile-de-France",
         "postal_code": "75001", "country": "France"}
NONE = dict.fromkeys(("line1", "line2", "city", "state", "postal_code", "country"), "")


def _stated(party) -> dict:
    return {key: getattr(party, key) for key in NONE}


async def _demo(client) -> tuple[dict, str]:
    """The demo company under a test country pack, and its customer Acme Corp."""
    token = await _token(client)
    auth = {"headers": {"Authorization": f"Bearer {token}"}}
    await _apply_country(client, auth, "zzES")
    await seed_demo.seed_items(client, token)
    contacts = await seed_demo.seed_contacts(client, token)
    return auth, next(c["id"] for c in contacts if c["name"] == "Acme Corp")


async def _address(client, auth, contact_id: str, address: dict) -> None:
    ok(await client.post(f"/crm/contacts/{contact_id}/addresses", headers=auth["headers"],
                         json={"address_type": "billing", "is_default": True, **address}))


async def _own_contact(client, auth) -> str:
    return ok(await client.get("/companies/me", headers=auth["headers"]))["settings"]["self_contact_id"]


async def _issued(client, auth, contact_id: str, kind: str = "invoice", **fields) -> str:
    did = await doc(client, auth, kind, [line(100.0, "zzes-iva-21", quantity=3) | {"discount_pct": 10}],
                    contact_id=contact_id, **fields)
    await finalized(client, auth, did)
    return did


async def _file(client, auth, doc_id: str, fmt: str):
    return await client.get(f"/docs/{doc_id}/{fmt}", headers=auth["headers"])


@pytest.mark.parametrize("kind", ["invoice", "credit_note"])
async def test_both_files_state_both_addresses_and_why_each_amount_is_added_or_taken_off(client, kind):
    auth, customer = await _demo(client)
    await _address(client, auth, await _own_contact(client, auth), SELLER)
    await _address(client, auth, customer, BUYER)
    did = await _issued(client, auth, customer, kind, discount=10, discount_type="flat", shipping=12,
                        shipping_taxes=[{"code_id": "zzes-iva-21"}])
    for fmt, reason in (("ubl", "AllowanceChargeReasonCode"), ("cii", "ReasonCode")):
        r = await _file(client, auth, did, fmt)
        assert r.status_code == 200, r.text
        read = READERS[fmt](r.content)
        assert _stated(read.seller) == NONE | SELLER | {"country": "ES"}, fmt
        assert _stated(read.buyer) == NONE | BUYER | {"country": "FR"}, fmt
        reasons = [el.text for el in ET.fromstring(r.content).iter() if el.tag.endswith(f"}}{reason}")]
        assert sorted(reasons) == ["95", "95", "FC"], fmt


@pytest.mark.parametrize("fmt", ["ubl", "cii"])
async def test_a_missing_country_is_asked_for_and_adding_it_lets_the_issued_invoice_out(client, fmt):
    """The refusal names whose address lacks it; the address printed stays as it was."""
    auth, customer = await _demo(client)
    own = await _own_contact(client, auth)
    await _address(client, auth, own, SELLER | {"country": ""})
    await _address(client, auth, customer, BUYER | {"country": ""})
    did = await _issued(client, auth, customer)

    r = await _file(client, auth, did, fmt)
    assert (r.status_code, r.json()["detail"]["message_key"]) == (422, "exchange.err_no_seller_country"), r.text
    assert ok(await client.get(f"/docs/{did}", headers=auth["headers"]))["status"] != "draft"
    assert (await client.get(f"/docs/{did}/pdf", headers=auth["headers"])).status_code == 200

    address = ok(await client.get(f"/crm/contacts/{own}", headers=auth["headers"]))["addresses"][0]
    ok(await client.patch(f"/crm/contacts/{own}/addresses/{address['address_id']}", headers=auth["headers"],
                          json={"country": "Spain"}))
    r = await _file(client, auth, did, fmt)
    assert (r.status_code, r.json()["detail"]["message_key"]) == (422, "exchange.err_no_buyer_country"), r.text

    printed = ok(await client.get(f"/docs/{did}", headers=auth["headers"]))["contact_billing_address"]
    ok(await client.patch(f"/docs/{did}", headers=auth["headers"], json={"fields_changed": {
        "contact_billing_address": {"old": printed, "new": f"{printed}, France"}}}))
    r = await _file(client, auth, did, fmt)
    assert r.status_code == 200, r.text
    read = READERS[fmt](r.content)
    assert (read.seller.country, read.buyer.country) == ("ES", "FR")
    assert read.buyer.line1 == printed


async def test_a_country_that_reads_as_a_state_goes_out_once_the_customers_address_names_it(client):
    """Tbilisi, Georgia is held as Atlanta, Georgia is; the country kept with the customer settles it."""
    auth, customer = await _demo(client)
    await _address(client, auth, await _own_contact(client, auth), SELLER)
    await _address(client, auth, customer, {"line1": "5 Rustaveli Ave, Tbilisi, Georgia"})
    did = await _issued(client, auth, customer)
    r = await _file(client, auth, did, "ubl")
    assert (r.status_code, r.json()["detail"]["message_key"]) == (422, "exchange.err_no_buyer_country"), r.text

    address = ok(await client.get(f"/crm/contacts/{customer}", headers=auth["headers"]))["addresses"][-1]
    ok(await client.patch(f"/crm/contacts/{customer}/addresses/{address['address_id']}", headers=auth["headers"],
                          json={"country": "Georgia"}))
    r = await _file(client, auth, did, "ubl")
    assert r.status_code == 200, r.text
    assert ubl.read(r.content).buyer.country == "GE"


async def test_a_received_file_books_the_address_it_states_and_one_without_is_still_read(client):
    from celerp.exchange.en16931 import to_document

    auth, customer = await _demo(client)
    await _address(client, auth, await _own_contact(client, auth), SELLER)
    await _address(client, auth, customer, BUYER)
    data = (await _file(client, auth, await _issued(client, auth, customer), "ubl")).content
    assert to_document(ubl.read(data))["company_address"] == "Calle Mayor 1, Madrid, 28013, Spain"
    root = ET.fromstring(data)
    for party in root.iter(f"{{{ubl._CAC}}}Party"):
        party.remove(party.find(f"{{{ubl._CAC}}}PostalAddress"))
    bare = ubl.read(ET.tostring(root))
    assert _stated(bare.seller) == NONE
    assert to_document(bare)["company_address"] == ""


@pytest.mark.parametrize("printed, records, home, expected", [
    # The stored address the document prints gives its parts, its country added later or not.
    ("Calle Mayor 1, Madrid, 28013", [{}, SELLER], None, SELLER | {"country": "ES"}),
    ("Calle Mayor 1\nMadrid\n28013\nSpain", [BUYER, SELLER], None, SELLER | {"country": "ES"}),
    # A location holds its text and its country apart.
    ("1 Main Street", [SELLER, {"text": "1 Main Street", "country": "DE"}], "ES",
     {"line1": "1 Main Street", "country": "DE"}),
    # None printed: the main one.
    ("", [SELLER, BUYER], None, SELLER | {"country": "ES"}),
    # A text of its own is line 1, in the country it ends with, else the main address's.
    ("Hauptstr. 5, 10115 Berlin, Deutschland", [SELLER], None, {"line1": "Hauptstr. 5, 10115 Berlin", "country": "DE"}),
    ("Gran Via 2, Madrid", [SELLER], "FR", {"line1": "Gran Via 2, Madrid", "country": "ES"}),
    ("5 High St, London, E1 6AN, GB", [], None, {"line1": "5 High St, London, E1 6AN", "country": "GB"}),
    # A US state is no country.
    ("1 Market St, San Francisco, CA", [], "US", {"line1": "1 Market St, San Francisco, CA", "country": "US"}),
    ("1 Market St, San Francisco, CA", [], None, {"line1": "1 Market St, San Francisco, CA"}),
    ("9 Peach St, Atlanta, Georgia", [], "US", {"line1": "9 Peach St, Atlanta, Georgia", "country": "US"}),
    ("9 Peach St, Atlanta, Georgia", [], None, {"line1": "9 Peach St, Atlanta, Georgia"}),
    ("9 Peach St, Atlanta, Georgia, 30303", [], None, {"line1": "9 Peach St, Atlanta, Georgia, 30303"}),
    ("9 Peach St, Atlanta, Georgia", [{"text": "9 Peach St, Atlanta, Georgia", "country": "US"}], None,
     {"line1": "9 Peach St, Atlanta, Georgia", "country": "US"}),
    # Georgia the country: after a postal code, or where the party's own address is there.
    ("5 Rustaveli Ave, Tbilisi, 0108, Georgia", [], None, {"line1": "5 Rustaveli Ave, Tbilisi, 0108", "country": "GE"}),
    ("5 Rustaveli Ave, Tbilisi, Georgia", [{"line1": "1 Main St", "country": "Georgia"}], None,
     {"line1": "5 Rustaveli Ave, Tbilisi", "country": "GE"}),
    ("5 Rustaveli Ave, Tbilisi, Georgia", [SELLER], None, {"line1": "5 Rustaveli Ave, Tbilisi", "country": "GE"}),
    # Two letters are a state's only when they are written as a code, with stops or without.
    ("Ringstrasse 1, Wien, Áo", [], None, {"line1": "Ringstrasse 1, Wien", "country": "AT"}),
    ("1 Main St, Los Angeles, C.A.", [], "US", {"line1": "1 Main St, Los Angeles, C.A.", "country": "US"}),
    # Never guessed: a country written that is none, or nothing to go by.
    ("Calle Mayor 1, Madrid", [{"line1": "Calle Mayor 1", "city": "Madrid", "country": "Atlantis"}], "ES",
     {"line1": "Calle Mayor 1", "city": "Madrid"}),
    ("", [], None, {}),
])
def test_the_printed_address_as_an_e_invoice_states_it(printed, records, home, expected):
    assert postal_address(printed, records, home) == NONE | expected


def test_a_country_is_known_by_its_code_and_its_name_in_any_language():
    from celerp.services.shipping import COUNTRIES

    assert [name for name in COUNTRIES if not country_code(name)] == []
    assert [country_code(v) for v in ("de", "Deutschland", "UK", "St. Lucia", "Österreich", "ประเทศไทย", "zzES", "", None)] \
        == ["DE", "DE", "GB", "LC", "AT", "TH", "", "", ""]
    assert [country_code(v) for v in ("U.K.", "u.s.", "U.S.A.", "U.A.E.", "el", "Ao", "bi", "Él")] \
        == ["GB", "US", "US", "AE", "GR", "AO", "BI", ""]


def test_every_country_name_shown_is_read_as_that_country():
    """In every language, also where a name without its accents is another country's code:
    Áo is Austria in Vietnamese and AO is Angola."""
    from celerp.tax_regimes import _countries, country_name
    from ui.i18n import available_langs

    shown = {(lang, code): country_name(code, lang) for lang in available_langs() for code in set(_countries().values())}
    assert {(key, name, country_code(name)) for key, name in shown.items() if country_code(name) != key[1]} == set()
