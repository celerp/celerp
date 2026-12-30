# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""A subscription row naming a contact who cannot be on its side (a customer on a purchasing
subscription, a vendor on a sales one) comes in with the name as text and a note, as a name
Celerp does not know does. A contact who can be on that side is linked."""
from __future__ import annotations

from html import escape

import pytest

from test_subscriptions_import_rows import HEAD, _count, books  # noqa: F401
from ui.i18n import t

pytestmark = pytest.mark.asyncio

# Who may be on which side: a contact without a type is a customer.
ON_SIDE = {"sales": {None, "customer", "both"}, "purchasing": {"vendor", "both"}}
NOT_A = {"sales": "customer", "purchasing": "vendor"}
KINDS = pytest.mark.parametrize("kind", [None, "customer", "vendor", "both"])
SIDES = pytest.mark.parametrize("side", ["sales", "purchasing"])


def _note(side: str) -> str:
    return escape(t(f"subscriptions_import.contact_not_{NOT_A[side]}", name="Hosting", contact="Ann"), quote=False)


@KINDS
@SIDES
@pytest.mark.parametrize("by", ["name", "id"])
async def test_the_row_comes_in_linked_or_with_the_name_and_a_note(books, kind, side, by):
    ann = await books.contact(name="Ann", **({"contact_type": kind} if kind else {}))
    text = HEAD + f"Hosting,{side},monthly,2026-01-01,{ann if by == 'id' else 'Ann'}\n"
    linked = kind in ON_SIDE[side]
    assert (_note(side) in await books.step("revalidate", text)) is not linked
    page = await books.step("confirm", text)
    assert _count(page, "msg.created") == 1, page
    assert (_note(side) in page) is not linked
    assert [(s.get("contact_id"), s["contact_name"]) for s in await books.subs()] == [(ann if linked else None, "Ann")]
    await books.step("confirm", text)
    assert len(await books.subs()) == 1


@SIDES
async def test_after_the_type_is_corrected_the_file_adds_nothing(books, side):
    ann = await books.contact(name="Ann", contact_type="vendor" if side == "sales" else "customer")
    text = HEAD + f"Hosting,{side},monthly,2026-01-01,Ann\n"
    await books.step("confirm", text)
    await books.edit(ann, contact_type="both")
    page = await books.step("confirm", text)
    assert _count(page, "msg.created") == 0 and _note(side) not in page
    assert [(s.get("contact_id"), s["contact_name"]) for s in await books.subs()] == [(None, "Ann")]


async def test_one_contact_on_both_sides_is_linked_where_it_fits(books):
    ann = await books.contact(name="Ann")
    page = await books.step("confirm", HEAD + "Hosting,sales,monthly,2026-01-01,Ann\nCare,purchasing,monthly,2026-01-01,Ann\n")
    assert _count(page, "msg.created") == 2
    assert [(s["name"], s.get("contact_id")) for s in await books.subs()] == [("Care", None), ("Hosting", ann)]
