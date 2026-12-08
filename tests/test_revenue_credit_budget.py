# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Credit notes against one invoice take its revenue back per account from one running budget.

A credit note's revenue part is linked (a line names the invoice line, so the account that line
was credited on) or unlinked (spread over the accounts the invoice sold on). Whatever the notes'
order, and however the same credits are split into notes or combined, every note conserves its
amount, never gives revenue back to an account (no negative take), never takes an account past
the revenue the invoice booked on it while the invoice still has revenue left, and the notes
land every account on the same final figure. A linked part takes its own account first; the
unlinked part is spread by the invoice's booked proportions over the room each account has
left. Where a ceiling binds, a later linked note may have to finish on another account what an
earlier unlinked note already took from its own, since posted entries are never rewritten.

The primitive (auto_je._revenue_credit) is checked over every order and grouping of small
histories, exhaustively, and over seeded random ones; the expected figures of the named cases
come from the contract, never from the implementation.

A discount account the invoice debited gives back its share the other way: the credited side runs
to the running net grossed up by the invoice's credited total over its net, the debited side to the
difference, both functions of the running net (links included). Figures are in minor units of the
currency (cents, whole yen, fils), over currencies of 2, 0 and 3 decimals."""
from __future__ import annotations

import itertools
import random

import pytest
from decimal import Decimal
from fractions import Fraction

D = Decimal
CUR = "USD"
CURRENCIES = {"USD": 2, "JPY": 0, "KWD": 3}
DISCOUNT = "4900"

# A note: ({account: linked cents}, unlinked cents).
Note = tuple[dict[str, int], int]


def _primitive():
    from celerp.services.auto_je import _revenue_credit

    return _revenue_credit


def _units(v, cur: str) -> int:
    d = D(v) * 10 ** CURRENCIES[cur]
    assert d == d.to_integral_value(), f"{v} is not whole minor units of {cur}"
    return int(d)


def _post(prim, sold: dict[str, int], given: dict[str, int], linked_before: dict[str, int], note: Note,
          cur: str = CUR) -> dict[str, int]:
    """One note's revenue credit per account, in minor units."""
    linked, unlinked = note
    q = D(10) ** CURRENCIES[cur]
    dec = lambda m: {c: D(v) / q for c, v in m.items() if v}  # noqa: E731
    out = prim(sorted((c, D(r) / q) for c, r in sold.items()), dec(given), dec(linked_before),
               dec(linked), D(unlinked) / q, cur)
    out = {c: _units(v, cur) for c, v in dict(out).items() if v}
    assert set(out) <= set(sold), f"credit on an account the invoice never sold on: {out}"
    return out


def _budget(sold: dict[str, int]) -> int:
    """What the notes can take back within the revenue: the sale's net, or its credited total
    when it nets to nothing or less (then the debited side takes no part)."""
    net = sum(sold.values())
    return net if net > 0 else sum(r for r in sold.values() if r > 0)


def _history(prim, sold: dict[str, int], notes: list[Note], given: dict[str, int] | None = None,
             linked_before: dict[str, int] | None = None, cur: str = CUR) -> tuple[list[dict[str, int]], dict[str, int]]:
    """Post ``notes`` in order after ``given`` (what earlier notes posted per account, of which
    ``linked_before`` was linked), asserting every intermediate state; the postings and the final
    per-account credit. A debited account's figures are negative (credited back)."""
    given = dict(given or {})
    lb = dict(linked_before or {})
    budget = _budget(sold)
    posts = []
    for note in notes:
        linked, unlinked = note
        amount = sum(linked.values()) + unlinked
        before = sum(given.values())
        post = _post(prim, sold, given, lb, note, cur)
        assert sum(post.values()) == amount, f"{note} posts {post}, not its {amount}"
        assert all(v * sold[c] >= 0 for c, v in post.items()), f"{note} gives revenue back: {post}"
        for c, v in post.items():
            given[c] = given.get(c, 0) + v
        for c, v in linked.items():
            lb[c] = lb.get(c, 0) + v
        if before + amount <= budget:
            over = {c: given.get(c, 0) for c in sold if abs(given.get(c, 0)) > abs(sold[c])}
            assert not over, f"{note} takes {over} past booked {sold} within the budget"
        posts.append(post)
    return posts, {c: v for c, v in given.items() if v}


def _merged(notes: list[Note]) -> Note:
    linked: dict[str, int] = {}
    for lk, _ in notes:
        for c, v in lk.items():
            linked[c] = linked.get(c, 0) + v
    return linked, sum(u for _, u in notes)


def _pieces(note: Note) -> list[Note]:
    """The note split into one note per linked account and one for the unlinked part."""
    linked, unlinked = note
    return [({c: v}, 0) for c, v in linked.items() if v] + ([({}, unlinked)] if unlinked else [])


def _check_one_answer(prim, sold: dict[str, int], notes: list[Note], cur: str = CUR) -> dict[str, int]:
    """Every order, the combined note and the split notes reach one final figure."""
    finals = {}
    for order in set(itertools.permutations(range(len(notes)))):
        finals[f"order {order}"] = _history(prim, sold, [notes[i] for i in order], cur=cur)[1]
    finals["combined"] = _history(prim, sold, [_merged(notes)], cur=cur)[1]
    finals["split"] = _history(prim, sold, [p for n in notes for p in _pieces(n)], cur=cur)[1]
    first = next(iter(finals.values()))
    assert all(f == first for f in finals.values()), f"{sold} {notes}: {finals}"
    return first


def _exact(sold: dict[str, int], linked: dict[str, int], unlinked: int) -> dict[str, Fraction]:
    """The contract's figure before rounding: each linked part on its account up to its booked
    revenue, the rest (and any linked excess) by booked proportion within the room left, and past
    the whole budget by booked proportion. With a debited account and a positive net, the credited
    side runs to the running net times credited / net and the debited side to the difference."""
    debited = {c: -r for c, r in sold.items() if r < 0}
    credited = {c: r for c, r in sold.items() if r > 0}
    running = Fraction(unlinked + sum(linked.values()))
    net = sum(sold.values())
    gross = running * sum(credited.values()) / net if debited and net > 0 else running
    out = _exact_credited(credited, linked, gross)
    for c, d in debited.items():
        out[c] = -(gross - running) * d / sum(debited.values()) if net > 0 else Fraction(0)
    return out


def _exact_credited(sold: dict[str, int], linked: dict[str, int], running: Fraction) -> dict[str, Fraction]:
    lk = {c: min(linked.get(c, 0), r) for c, r in sold.items()}
    pool = running - sum(lk.values())
    room = {c: r - lk[c] for c, r in sold.items()}
    total_r = sum(sold.values())
    if pool >= sum(room.values()):
        return {c: r + (pool - sum(room.values())) * r / total_r for c, r in sold.items()}
    # The level t where sum(min(room, t * booked)) meets the pool, solved exactly: accounts fill
    # up in order of room / booked, and between two of those the sum grows linearly in t.
    capped, free = Fraction(0), Fraction(total_r)
    for c in sorted(sold, key=lambda c: Fraction(room[c], sold[c])):
        if capped + Fraction(room[c], sold[c]) * free >= pool:
            break
        capped, free = capped + room[c], free - sold[c]
    level = (pool - capped) / free
    return {c: lk[c] + min(room[c], level * r) for c, r in sold.items()}


# ── Named cases ─────────────────────────────────────────────────────────────

AB = {"4000": 10000, "4100": 10000}


def test_owner_case_linked_and_unlinked_land_the_same_in_either_order():
    """A 100, B 100; linked A 50 and unlinked 50: the unlinked 50 goes by booked proportion
    (25 / 25) whichever comes first, the linked 50 stays on A."""
    prim = _primitive()
    linked, unlinked = ({"4000": 5000}, 0), ({}, 5000)
    assert _history(prim, AB, [unlinked, linked]) == ([{"4000": 2500, "4100": 2500}, {"4000": 5000}],
                                                      {"4000": 7500, "4100": 2500})
    assert _history(prim, AB, [linked, unlinked]) == ([{"4000": 5000}, {"4000": 2500, "4100": 2500}],
                                                      {"4000": 7500, "4100": 2500})
    assert _history(prim, AB, [({"4000": 5000}, 5000)])[1] == {"4000": 7500, "4100": 2500}
    assert _history(prim, AB, [({}, 2500), ({}, 2500), linked])[1] == {"4000": 7500, "4100": 2500}


def test_r48_a_linked_note_after_an_unlinked_one_never_overdraws_its_account():
    """A 100, B 100; unlinked 100 then linked A 100 credits every account its whole revenue, as
    the other order does; A, half taken already, gives the linked note only what it has left."""
    prim = _primitive()
    linked, unlinked = ({"4000": 10000}, 0), ({}, 10000)
    assert _history(prim, AB, [unlinked, linked]) == ([{"4000": 5000, "4100": 5000}, {"4000": 5000, "4100": 5000}],
                                                      {"4000": 10000, "4100": 10000})
    assert _history(prim, AB, [linked, unlinked]) == ([{"4000": 10000}, {"4100": 10000}],
                                                      {"4000": 10000, "4100": 10000})


def test_a_linked_line_past_its_account_spills_by_proportion_never_past_the_others():
    prim = _primitive()
    assert _history(prim, AB, [({"4000": 15000}, 0)])[1] == {"4000": 10000, "4100": 5000}
    assert _history(prim, AB, [({"4000": 15000}, 10000)])[1] == {"4000": 12500, "4100": 12500}


# ── Exhaustive small domains ───────────────────────────────────────────────

def _kinds(accounts: list[str], values: tuple[int, ...]) -> list[Note]:
    kinds: list[Note] = [({}, v) for v in values]
    kinds += [({c: v}, 0) for c in accounts for v in values]
    kinds += [({c: values[1]}, values[1]) for c in accounts]
    return kinds


def _domain(n_accounts: int, booked: tuple[int, ...], values: tuple[int, ...], max_notes: int,
            debits: tuple[int, ...] = (0,), kinds=_kinds):
    """Every invoice of ``n_accounts`` credited accounts (and a discount account debited each of
    ``debits``, 0 for none) with every multiset of 1 to ``max_notes`` notes."""
    accounts = [f"4{i}00" for i in range(n_accounts)]
    notes_from = kinds(accounts, values)
    for rs in itertools.product(booked, repeat=n_accounts):
        for d in debits:
            sold = {**dict(zip(accounts, rs)), **({DISCOUNT: -d} if d else {})}
            for n in range(1, max_notes + 1):
                for combo in itertools.combinations_with_replacement(range(len(notes_from)), n):
                    yield sold, [notes_from[i] for i in combo]


def _assert_contract(prim, sold: dict[str, int], notes: list[Note], cur: str = CUR) -> None:
    final = _check_one_answer(prim, sold, notes, cur)
    linked, unlinked = _merged(notes)
    exact = _exact(sold, linked, unlinked)
    off = {c: (final.get(c, 0), float(x)) for c, x in exact.items() if abs(final.get(c, 0) - x) >= 1}
    assert not off, f"{cur} {sold} {notes}: final off the contract by a minor unit or more {off}"


@pytest.mark.parametrize("cur", CURRENCIES)
def test_every_order_and_grouping_over_two_accounts_reaches_one_answer(cur):
    prim = _primitive()
    for sold, notes in _domain(2, (1, 5, 10), (1, 5, 10), 3):
        _assert_contract(prim, sold, notes, cur)


@pytest.mark.parametrize("cur", CURRENCIES)
def test_every_order_and_grouping_over_three_accounts_reaches_one_answer(cur):
    prim = _primitive()
    for sold, notes in _domain(3, (1, 4, 10), (1, 3, 10), 2):
        _assert_contract(prim, sold, notes, cur)


@pytest.mark.parametrize("cur", CURRENCIES)
def test_with_a_discount_account_every_order_and_grouping_reaches_one_answer(cur):
    """The debited side gives back at most what the sale debited, the net of every note is its
    amount, and the final figures, discount account included, are one answer; a debit as large
    as the credits (the sale nets to nothing or less) leaves the discount account alone."""
    prim = _primitive()
    for sold, notes in _domain(2, (5, 10), (1, 5, 10), 3, debits=(3, 30)):
        final = _check_one_answer(prim, sold, notes, cur)
        if sum(sold.values()) <= 0:
            assert not final.get(DISCOUNT), (sold, notes, final)
        linked, unlinked = _merged(notes)
        exact = _exact(sold, linked, unlinked)
        off = {c: (final.get(c, 0), float(x)) for c, x in exact.items() if abs(final.get(c, 0) - x) >= 1}
        assert not off, f"{cur} {sold} {notes}: final off the contract {off}"


def _with_fee(accounts: list[str], values: tuple[int, ...]) -> list[Note]:
    """Notes of which some carry a fee (a negative unlinked part) under their linked lines."""
    return _kinds(accounts, values) + [({c: values[-1]}, -values[0]) for c in accounts]


def test_a_note_with_a_fee_line_conserves_and_never_overdraws_or_gives_revenue_back():
    """A negative unlinked part (a fee kept off the credit) lowers the running unlinked total, so
    one answer for every order is not promised (a posted note is never rewritten and no note gives
    revenue back); every note still posts exactly its amount, never takes an account the wrong way
    and never past its booked revenue within the budget (_history asserts each state)."""
    prim = _primitive()
    for sold, notes in _domain(2, (5, 10), (1, 4), 2, debits=(0, 3), kinds=_with_fee):
        for order in itertools.permutations(notes):
            _history(prim, sold, list(order))
    assert _history(prim, AB, [({"4000": 5000}, -1000)])[1] == {"4000": 4000}


def test_a_fee_leaving_the_links_past_the_running_total_splits_it_by_the_links():
    """A 200, B 200; a note linked to B for 20, then one linked to A for 20 and B for 40 less a fee
    of 10: the links (A 20, B 60) pass the running total of 70, which they share by link (A 17.50,
    B 52.50) as one note of both would; B, 20 given already, takes 32.50 of the second note."""
    prim = _primitive()
    sold = {"4000": 20000, "4100": 20000}
    assert _history(prim, sold, [({"4100": 2000}, 0), ({"4000": 2000, "4100": 4000}, -1000)]) == (
        [{"4100": 2000}, {"4000": 1750, "4100": 3250}], {"4000": 1750, "4100": 5250})
    assert _history(prim, sold, [({"4000": 2000, "4100": 6000}, -1000)])[1] == {"4000": 1750, "4100": 5250}


def test_a_linked_note_with_room_on_its_account_posts_exactly_its_link():
    """While no ceiling binds, a linked-only note credits its account and nothing else, so an
    explicit link wins inside the budget."""
    prim = _primitive()
    for sold, notes in _domain(2, (5, 10), (1, 3), 3):
        given: dict[str, int] = {}
        lb: dict[str, int] = {}
        for note in notes:
            linked, unlinked = note
            post = _post(prim, sold, given, lb, note)
            after_l = {c: lb.get(c, 0) + linked.get(c, 0) for c in sold}
            after_u = sum(given.values()) - sum(lb.values()) + unlinked
            total_r = sum(sold.values())
            free = all(after_l[c] + Fraction(after_u * r, total_r) + 1 <= r for c, r in sold.items())
            if free and not unlinked:
                assert post == {c: v for c, v in linked.items() if v}, f"{sold} {notes}: {note} posts {post}"
            for c, v in post.items():
                given[c] = given.get(c, 0) + v
            for c, v in linked.items():
                lb[c] = lb.get(c, 0) + v


# ── Seeded random ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("cur", CURRENCIES)
def test_random_histories_split_and_combined_reach_one_answer(cur):
    prim = _primitive()
    rng = random.Random(4320)
    accounts = ["4000", "4100", "4200"]
    for _ in range(150):
        sold = {c: rng.randint(1, 30000) for c in accounts[:rng.randint(2, 3)]}
        if rng.random() < 0.3:
            sold[DISCOUNT] = -rng.randint(1, sum(sold.values()) - 1)
        budget = _budget(sold)
        notes: list[Note] = []
        for _ in range(rng.randint(2, 4)):
            linked = {c: rng.randint(1, max(1, sold[c] // 2)) for c in sold if sold[c] > 0 and rng.random() < 0.4}
            notes.append((linked, rng.randint(0, budget // 3) if rng.random() < 0.7 or not linked else 0))
        notes = [n for n in notes if sum(n[0].values()) + n[1]]
        if notes:
            _assert_contract(prim, sold, notes, cur)


def test_past_the_whole_revenue_every_account_is_full_and_the_rest_goes_by_proportion():
    prim = _primitive()
    for notes in itertools.permutations([({}, 15000), ({"4000": 6000}, 0), ({"4100": 3000}, 0)]):
        posts, final = _history(prim, AB, list(notes))
        assert final == {"4000": 12000, "4100": 12000}, (notes, posts)


def test_after_a_note_posted_before_this_rule_every_later_note_keeps_the_states_and_one_answer():
    """A note posted before notes recorded their linked part stays as posted and counts by its
    posted lines, pinned on its accounts like a linked part; the notes after it still conserve,
    never give revenue back, never overdraw an account, and reach one answer in every order."""
    prim = _primitive()
    for legacy in ({"4000": 10000}, {"4000": 6000}, {"4100": 4000, "4000": 1000}):
        finals = {repr(notes): _history(prim, AB, list(notes), given=legacy, linked_before=legacy)[1]
                  for notes in itertools.permutations([({}, 5000), ({"4000": 2000}, 0), ({"4100": 1000}, 1000)])}
        assert len({repr(f) for f in finals.values()}) == 1, (legacy, finals)
    rng = random.Random(4321)
    for _ in range(100):
        sold = {c: rng.randint(1, 3000) for c in ("4000", "4100", "4200")}
        legacy = {c: rng.randint(0, sold[c]) for c in sold if rng.random() < 0.5}
        notes = [({c: rng.randint(1, 500) for c in sold if rng.random() < 0.3}, rng.randint(0, 800)) for _ in range(3)]
        finals = {repr(_history(prim, sold, list(p), given=legacy, linked_before=legacy)[1])
                  for p in itertools.permutations([n for n in notes if sum(n[0].values()) + n[1]])}
        assert len(finals) <= 1, (sold, legacy, notes, finals)
