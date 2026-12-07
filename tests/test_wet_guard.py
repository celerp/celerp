# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One job, one function: the source holds no copy and no second implementation of a job
beyond tests/wet_baseline.json, the baseline holds nothing the source no longer does, each
detector catches a copy written with a different body while letting a caller of the owner
through, and a change is judged by what it writes: a baselined copy is deleted or made an
adapter, never patched, and every refusal names the function to keep."""

from __future__ import annotations

import dataclasses
import json
import os
import pickle
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")
sys.path.insert(0, SCRIPTS)

import wet_guard  # noqa: E402
from shipped_sources import APP_ROOTS, REPO  # noqa: E402
from wet_guard import (GuardError, check_problems, compare, edit_problems, grown_problems,  # noqa: E402
                       load_baseline, load_config, new_problems)

ENGINE = os.path.join(SCRIPTS, "wet_guard.py")

# The repository's own jobs, so every fixture also proves this repository's registry.
CFG = load_config(REPO)
OWNER = {job.name: job.owner for job in CFG.jobs}
EMPTY = {"groups": [], "jobs": {}, "exemptions": {}}


def scan(sources, cfg=CFG, exempt=()):
    return wet_guard.scan(cfg, sources, exempt)


def scan_with_owners(sources):
    """``sources`` beside a stand-in for each job's owner, as the whole repository has them."""
    owners = {}
    for owner in filter(None, OWNER.values()):
        rel, name = owner.split("::")
        owners[rel] = owners.get(rel, "") + f"def {name}(*args):\n    return {name!r}, args\n"
    return scan({**owners, **sources})


def test_the_source_has_no_wet_code_beyond_the_baseline():
    baseline = load_baseline(CFG)
    problems = check_problems(compare(wet_guard.scan(CFG, exempt=baseline["exemptions"]), baseline, CFG), CFG)
    assert not problems, "\n".join(problems[:40])


def test_the_guard_reads_every_app_root():
    assert CFG.roots == APP_ROOTS


def _hits(source: str) -> dict[str, str]:
    return scan({"m.py": source}).hits


# A part's share of a whole, written by hand: one body per spelling, none the owner's.
_SPLIT = '''
def share(amount, part, whole, currency):
    return round_money(amount * part / whole, currency)
'''
_SPLIT_RATIO_NAME = '''
def share(amount, part, whole, currency):
    ratio = part / whole
    return round_money(amount * ratio, currency)
'''
_SPLIT_RATIO_HELPER = '''
def _ratio(part, whole):
    return part / whole

def share(amount, part, whole, currency):
    return round_money(amount * _ratio(part, whole), currency)
'''
_SPLIT_CENTS = '''
def share(amount, part, whole):
    return round(amount * part / whole, 2)
'''
_SPLIT_QUANTIZE = '''
def share(amount, part, whole):
    return (amount * part / whole).quantize(Decimal("0.01"))
'''
_SPLIT_REMAINDER = '''
def spread(amount, n, currency):
    out = [round_money(amount, currency) for _ in range(n)]
    out[-1] += amount - money_total(out)
    return out
'''
_SPLIT_REMAINDER_ASSIGN = '''
def spread(amount, n, currency):
    out = [round_money(amount / n, currency) for _ in range(n)]
    out[-1] = amount - money_total(out[:-1])
    return out
'''
_SPLIT_LAMBDA = '''
share = lambda amount, part, whole, currency: round_money(amount * part / whole, currency)
'''
_SPLIT_BESIDE_OWNER_CALL = '''
def both(parts, take, amount, part, whole, currency):
    shares = booked_shares(parts, take, currency)
    return shares, round_money(amount * part / whole, currency)
'''
_SPLIT_CALLER = '''
def share(parts, take, currency):
    return booked_shares(parts, take, currency)
'''
_FX = '''
def converted(amount, doc_rate, base_rate, dp):
    return round_money(amount * doc_rate / base_rate, dp)
'''
_HOURS = '''
def estimate(cost, labor, qty, n, currency):
    hours_per_unit = labor / qty
    return round_money(cost, currency), round(hours_per_unit * n, 2)
'''
_LOT = '''
def drawn(state, take, currency):
    qty = to_decimal(state["quantity"])
    return round_money(to_decimal(state["cost_total"]) * take / qty, currency)
'''
_ROUND = '''
def cents(value, currency):
    return value.quantize(Decimal(10) ** -currency_dp(currency))
'''
_ROUND_BUILTIN = '''
def cents(value, currency):
    return round(value, currency_dp(currency))
'''
_ROUND_LOCAL = '''
def cents(value, currency):
    dp = currency_dp(currency)
    return round(value, dp)
'''
_ROUND_CALLER = '''
def cents(value, currency):
    return round_places(value, currency_dp(currency))
'''
_PAGES = '''
async def every(client):
    items, offset = [], 0
    while True:
        page = await client.get("/x", params={"offset": offset})
        items.extend(page)
        offset += len(page)
        if not page:
            return items
'''
_PAGES_HAS_MORE = '''
def every(client):
    items, after = [], None
    while True:
        page = client.get("/x", starting_after=after)
        items.extend(page["data"])
        if not page["has_more"]:
            return items
        after = page["data"][-1]["id"]
'''
_PAGES_ADDED = '''
async def every(client):
    items = []
    cursor = None
    while True:
        page = await client.get("/x", params={"cursor": cursor})
        items += page["data"]
        cursor = page.get("next_cursor")
        if not cursor:
            return items
'''
_WRAP = '''
def wrap_label(text, widths):
    lines, offset = [], 0
    while offset < len(text):
        size = widths.get(text[offset], 1)
        lines.append(text[offset:offset + size])
        offset += size
    return lines
'''
_REFUSAL = '''
def problem(key, text, **params):
    return {"message": text, "message_key": key, "params": params}
'''
_REFUSAL_CALL = '''
def problem(key, text):
    return dict(message=text, message_key=key)
'''
_REFUSAL_DETAIL = '''
def check(ok, key, text):
    if not ok:
        raise HTTPException(status_code=400, detail={"message": text, "message_key": key})
'''
_REFUSAL_CALLER = '''
def problem(key, text, **params):
    return refusal(key, text, **params)
'''
_NOTICE = '''
def in_reader_language(item, keys):
    for part in ("title", "body"):
        item[part] = refusal_text({"message": item[part], "message_key": keys[part]})
    return item
'''
_REFUSED = '''
def _refused(status, key, message, **params):
    return HTTPException(status_code=status, detail=refusal(key, message, **params))
'''
_REFUSED_NAMED = '''
def _refused(status, key, message, **params):
    exc = HTTPException(status_code=status, detail=refusal(key, message, **params))
    return exc
'''
_NAMED_REFUSAL = '''
def _not_found(entity_id):
    return HTTPException(status_code=404, detail=refusal("x.not_found", "Not found", id=entity_id))
'''
_SPLIT_PRORATED = '''
def landed_share(total, part, whole, currency):
    prorated = part / whole
    return round_money(total * prorated, currency)
'''
_SPLIT_RATE_INSIDE_A_WORD = '''
def discount_share(discount, line_amount, separate_subtotal, currency):
    return round_money(discount * line_amount / separate_subtotal, currency)
'''
_SPLIT_SHARE_RATE = '''
def freight_share(total, qty, total_qty, currency):
    share_rate = qty / total_qty
    return round_money(to_decimal(total) * share_rate, currency)
'''
_SPLIT_GUARDED_HELPER = '''
def _fraction(part, whole):
    if not whole:
        return Decimal(0)
    return Decimal(part) / Decimal(whole)


def cost_share(total, part, whole, currency):
    return round_money(total * _fraction(part, whole), currency)
'''
_PAGES_LIST_PLUS = '''
async def all_orders(client):
    out, url = [], "/orders"
    while url:
        data = await client.get(url)
        out = out + data["items"]
        url = data.get("next_page")
    return out
'''
_HOURS_PER_UNIT = '''
def est_cost(cost, hours, qty, currency):
    hours_per_unit = hours / qty
    return round_money(cost * hours_per_unit, currency)
'''
_SPLIT_CENT_CONSTANT = '''
CENT = Decimal("0.01")

def line_share(total, part, whole):
    return (Decimal(total) * part / whole).quantize(CENT, ROUND_HALF_UP)
'''
_ROUND_TWO_PLACES = '''
def tidy(amount):
    return round(Decimal(amount), 2)
'''
_ROUND_QUANTIZE_CENT = '''
def tidy(amount):
    return Decimal(amount).quantize(Decimal("0.01"), ROUND_HALF_UP)
'''
_PAGES_COUNT = '''
async def all_orders(client):
    out = []
    for page in itertools.count(1):
        data = await client.get("/orders", params={"page": page})
        out.extend(data["items"])
        if not data["has_more"]:
            return out
'''
_PAGES_RANGE = '''
async def all_orders(client):
    out, cursor = [], None
    for _ in range(100):
        data = await client.get("/orders", params={"cursor": cursor})
        out.extend(data["items"])
        cursor = data.get("next_cursor")
        if not cursor:
            break
    return out
'''
_REFUSAL_NAMED_DETAIL = '''
def denial(key, **params):
    body = {"message": key, "message_key": key, "params": params}
    return HTTPException(status_code=409, detail=body)
'''
_REFUSAL_CONTENT = '''
def denied(text, key):
    return JSONResponse(status_code=409, content={"message": text, "message_key": key})
'''
_UNIT_WEIGHT = '''
def price_for_weight(price_per_kg, grams, unit_grams, currency):
    return round_money(price_per_kg * grams / unit_grams, currency)
'''
_DAY_COUNT = '''
def daily_accrual(monthly, days_used, days_in_month, currency):
    return round_money(monthly * days_used / days_in_month, currency)
'''
_PERCENT_SHOWN = '''
def part(fraction):
    fraction = Decimal(str(fraction or 1))
    return f"{(fraction * 100).quantize(Decimal('0.01')).normalize():f}%"
'''
_BATCHES = '''
async def send(client, chosen):
    results = []
    for offset in range(0, len(chosen), 50):
        results.extend(await client.post("/x", json=chosen[offset:offset + 50]))
    return results
'''

CAUGHT = {
    "ratio": (_SPLIT, "money split"), "ratio-name": (_SPLIT_RATIO_NAME, "money split"),
    "ratio-helper": (_SPLIT_RATIO_HELPER, "money split"), "round-cents": (_SPLIT_CENTS, "money split"),
    "quantize-cents": (_SPLIT_QUANTIZE, "money split"), "remainder": (_SPLIT_REMAINDER, "money split"),
    "remainder-assigned": (_SPLIT_REMAINDER_ASSIGN, "money split"), "lambda": (_SPLIT_LAMBDA, "money split"),
    "beside-owner-call": (_SPLIT_BESIDE_OWNER_CALL, "money split"), "lot-cost": (_LOT, "lot cost division"),
    "quantize": (_ROUND, "money rounding"), "round": (_ROUND_BUILTIN, "money rounding"),
    "places-in-local": (_ROUND_LOCAL, "money rounding"), "offset": (_PAGES, "page following"),
    "has-more": (_PAGES_HAS_MORE, "page following"), "plus-equals": (_PAGES_ADDED, "page following"),
    "refusal-dict": (_REFUSAL, "refusal shape"), "refusal-dict-call": (_REFUSAL_CALL, "refusal shape"),
    "refusal-detail": (_REFUSAL_DETAIL, "refusal shape"), "refused-factory": (_REFUSED, "refusal exception"),
    "refused-factory-named": (_REFUSED_NAMED, "refusal exception"),
    "prorated": (_SPLIT_PRORATED, "money split"), "rate-inside-a-word": (_SPLIT_RATE_INSIDE_A_WORD, "money split"),
    "cent-constant": (_SPLIT_CENT_CONSTANT, "money split"), "round-two-places": (_ROUND_TWO_PLACES, "money rounding"),
    "quantize-cent": (_ROUND_QUANTIZE_CENT, "money rounding"), "for-count": (_PAGES_COUNT, "page following"),
    "for-range": (_PAGES_RANGE, "page following"), "named-detail": (_REFUSAL_NAMED_DETAIL, "refusal shape"),
    "response-content": (_REFUSAL_CONTENT, "refusal shape"),
    "share-rate": (_SPLIT_SHARE_RATE, "money split"), "guarded-ratio-helper": (_SPLIT_GUARDED_HELPER, "money split"),
    "list-plus": (_PAGES_LIST_PLUS, "page following"),
}
PASSED = {
    "calls-booked-shares": _SPLIT_CALLER, "calls-round-places": _ROUND_CALLER, "calls-refusal": _REFUSAL_CALLER,
    "one-named-refusal": _NAMED_REFUSAL, "fx-conversion": _FX, "hours": _HOURS, "text-wrapping": _WRAP,
    "notice-translation": _NOTICE, "half": "def half(amount):\n    return round(amount / 2, 2)\n",
    "percent": "def pct(part, whole):\n    return round_money(part * 100 / whole, 'USD')\n",
    "hours-per-unit": _HOURS_PER_UNIT, "unit-weight": _UNIT_WEIGHT, "day-count": _DAY_COUNT, "percent-shown": _PERCENT_SHOWN, "batches": _BATCHES,
    "float-two-places": "def gb(n):\n    return round(n / 1024 ** 3, 2)\n",
}


@pytest.mark.parametrize("source, job", CAUGHT.values(), ids=CAUGHT.keys())
def test_a_second_implementation_written_differently_is_caught(source, job):
    assert list(_hits(source).values()) == [job]


@pytest.mark.parametrize("source", PASSED.values(), ids=PASSED.keys())
def test_a_caller_of_the_owner_or_other_work_is_not_a_hit(source):
    assert _hits(source) == {}


def test_the_owner_its_helpers_and_what_it_holds_are_not_hits():
    owner_rel, owner_name = OWNER["money split"].split("::")
    source = f"def {owner_name}(amount, parts, whole, currency):\n" \
             "    def part(p):\n        return round_money(amount * p / whole, currency)\n" \
             "    return [part(p) for p in parts] + _rest(amount, parts, whole, currency)\n" \
             "def _rest(amount, parts, whole, currency):\n    return _more(amount, parts, whole, currency)\n" \
             "def _more(amount, parts, whole, currency):\n    return [round_money(amount * p / whole, currency) for p in parts]\n"
    assert scan({owner_rel: source}).hits == {}
    # The same helper, not called by the owner, is a second implementation.
    alone = source.replace(" + _rest(amount, parts, whole, currency)", "")
    assert scan({owner_rel: alone}).hits == {f"{owner_rel}::_more": "money split"}


def test_a_function_nested_in_another_is_read_on_its_own():
    source = "def outer(amount, part, whole, currency):\n" \
             "    def inner(x):\n        return x\n    return inner(round_money(amount, currency))\n"
    assert _hits(source) == {}
    nested = source.replace("return x", "return round_money(x * part / whole, currency)")
    assert _hits(nested) == {"m.py::outer.inner": "money split"}


_ROUTE = '''
async def {name}(request, entity_id):
    token = request.cookies.get("token")
    if not token:
        return RedirectResponse("/login", status_code=302)
    form = await request.form()
    note = (form.get("{field}") or "").strip()
    try:
        await api.{call}(token, entity_id, {{"note": note, "kind": "{kind}"}})
    except APIError as exc:
        return render_error(exc.detail, status=exc.status)
    rows = await api.list_notes(token, entity_id)
    return render_notes(rows, entity_id, editable=True)
'''


def test_a_renamed_copy_with_other_literals_is_one_group():
    source = _ROUTE.format(name="add_doc_note", field="note", call="add_note", kind="doc") + \
        _ROUTE.format(name="add_list_note", field="body", call="add_note", kind="list")
    assert scan({"m.py": source}).groups == [frozenset({"m.py::add_doc_note", "m.py::add_list_note"})]


def test_a_copy_calling_other_helpers_or_a_small_getter_is_not_a_group():
    other = _ROUTE.format(name="b", field="note", call="add_note", kind="doc").replace(
        "render_notes", "render_list").replace("list_notes", "list_lines").replace("render_error", "toast")
    getters = "def a(self):\n    return self.x\ndef b2(self):\n    return self.y\n"
    assert scan({"m.py": _ROUTE.format(name="a", field="note", call="add_note", kind="doc") + other
                 + getters}).groups == []


def test_an_identical_body_below_min_tokens_is_not_a_group():
    source = "def a(x):\n    return x + LIMIT\ndef b(y):\n    return y + LIMIT\n"
    assert scan({"m.py": source}).groups == []


def test_thin_wrappers_of_one_function_are_not_copies_of_each_other():
    keywords = ", ".join(f"k{i}=K{i}" for i in range(25))
    source = f"def a(request):\n    return keep_uploads(request, kind='doc', {keywords})\n" \
             f"async def b(request):\n    return await keep_uploads(request, kind='memo', {keywords})\n"
    found = scan({"m.py": source})
    assert found.groups == [] and found.by_place["m.py::a"].delegate == "keep_uploads"
    assert found.by_place["m.py::a"].size >= CFG.min_tokens
    # Computing in what it hands over makes it more than a delegate.
    computed = source.replace("kind='doc'", "kind=request.kind + 'x'")
    assert scan({"m.py": computed}).by_place["m.py::a"].delegate is None


def test_interface_declarations_are_not_copies():
    source = "class Port:\n    def read(self):\n        \"\"\"Read.\"\"\"\n        raise NotImplementedError\n" \
             "    def write(self, x):\n        raise NotImplementedError()\n" \
             "    def close(self):\n        ...\n    def flush(self):\n        pass\n    def size(self):\n        \"\"\"Size.\"\"\"\n"
    assert scan({"m.py": source}).groups == []


_THREE = _ROUTE.format(name="a", field="note", call="add_note", kind="doc") + \
    _ROUTE.format(name="b", field="note", call="add_note", kind="list") + \
    _ROUTE.format(name="c", field="note", call="add_note", kind="memo")


def _baseline(members, copies=()):
    return {"groups": [{"members": sorted(members), "keep": "m.py::a", "approval": "test"}] if members else [],
            "jobs": {"money split": {"owner": OWNER["money split"], "copies": {c: f"test {c}" for c in copies}}}
            if copies else {}, "exemptions": {}}


def test_the_baseline_only_shrinks():
    found = scan_with_owners({"m.py": _THREE})
    assert check_problems(compare(found, _baseline({"m.py::a", "m.py::b", "m.py::c"}), CFG), CFG) == []
    # A new copy joins the group: refused.
    assert check_problems(compare(found, _baseline({"m.py::a", "m.py::b"}), CFG), CFG)
    # A copy deleted: the entry no longer matches and must shrink.
    smaller = scan_with_owners({"m.py": _THREE.split("\nasync def c")[0]})
    problems = check_problems(compare(smaller, _baseline({"m.py::a", "m.py::b", "m.py::c"}), CFG), CFG)
    assert problems == ["baseline entry no longer matches, rewrite it (--write-baseline): m.py::c"]


def test_a_new_second_implementation_and_a_stale_one_both_fail():
    found = scan_with_owners({"m.py": _SPLIT})
    assert check_problems(compare(found, _baseline(set(), ["m.py::share"]), CFG), CFG) == []
    assert check_problems(compare(found, EMPTY, CFG), CFG) == [
        f"m.py::share is a second money split: call {OWNER['money split']}, delete the copy (not in the baseline)"]
    gone = scan_with_owners({"m.py": _SPLIT_CALLER})
    assert check_problems(compare(gone, _baseline(set(), ["m.py::share"]), CFG), CFG) == [
        "baseline copy of money split no longer matches, rewrite it (--write-baseline): m.py::share"]


def test_writing_the_baseline_adds_one_entry_per_run_each_with_its_own_approval(tmp_path):
    cfg = dataclasses.replace(CFG, root=tmp_path)
    found = scan_with_owners({"m.py": _SPLIT + _THREE})
    assert wet_guard.write_baseline(found, EMPTY, None, cfg)[0].startswith("refused: 2 new entries")
    assert wet_guard.write_baseline(found, EMPTY, "first", cfg)[0].startswith("refused: 2 new entries; name the one")
    assert not cfg.baseline_path.exists()
    assert wet_guard.write_baseline(found, EMPTY, "first", cfg, only="m.py::share") == []
    written = load_baseline(cfg)
    assert written["jobs"]["money split"]["copies"] == {"m.py::share": "first"} and written["groups"] == []
    assert wet_guard.write_baseline(found, written, "first", cfg)[0].startswith("refused: that approval text")
    assert wet_guard.write_baseline(found, written, "second", cfg) == []
    assert [g["approval"] for g in load_baseline(cfg)["groups"]] == ["second"]
    smaller = scan_with_owners({"m.py": _SPLIT_CALLER + _THREE})
    assert wet_guard.write_baseline(smaller, load_baseline(cfg), None, cfg) == []
    assert load_baseline(cfg)["jobs"] == {}



_LONG_SPLIT = '''
def {name}(amount, parts, whole, currency):
    shares, seen = [], set()
    for key, part in parts.items():
        if part <= 0 or key in seen:
            continue
        seen.add(key)
        shares.append({{"key": key, "amount": round_money(amount * part / whole, currency)}})
    return sorted(shares, key=lambda share: share["key"])
'''


def test_a_place_in_two_new_entries_is_added_one_entry_per_run(tmp_path):
    cfg = dataclasses.replace(CFG, root=tmp_path)
    found = scan_with_owners({"m.py": _LONG_SPLIT.format(name="first") + _LONG_SPLIT.format(name="second")})
    assert {"m.py::first", "m.py::second"} in [set(g) for g in found.groups]
    assert wet_guard.write_baseline(found, EMPTY, "the pair", cfg, only="m.py::first") == []
    written = load_baseline(cfg)
    assert [g["approval"] for g in written["groups"]] == ["the pair"] and written["jobs"] == {}
    assert wet_guard.write_baseline(found, written, "the pair", cfg, only="m.py::first")[0].startswith(
        "refused: that approval text")
    assert wet_guard.write_baseline(found, written, "first as a split", cfg, only="m.py::first") == []
    assert load_baseline(cfg)["jobs"]["money split"]["copies"] == {"m.py::first": "first as a split"}

_ADAPTER = '''
def share(amount, part, whole, currency):
    w = int(whole)
    if w <= 0:
        raise ValueError("whole")
    return booked_shares([amount], [part - 0], currency)[0]
'''
_LOGIC_AND_OWNER_CALL = '''
def share(amount, part, whole, currency):
    piece = round_money(amount * part / whole, currency)
    return booked_shares([piece], [1], currency)
'''


def test_editing_a_baselined_copy_is_refused_unless_deleted_or_made_an_adapter():
    before = _baseline({"m.py::a", "m.py::b", "m.py::c"}, ["m.py::share"])
    found = scan({"m.py": _THREE + _SPLIT})
    assert edit_problems(found, {"m.py::b"}, before, CFG) == [
        "m.py::b is a baselined copy of m.py::a: patching a copy is refused; delete it, or make it only call a "
        "(or a function both call), argument checks allowed"]
    assert edit_problems(found, {"m.py::share"}, before, CFG) == [
        f"m.py::share is a baselined second money split: patching it is refused; delete it, or make it only call "
        f"{OWNER['money split']}, argument checks allowed, no money split of its own"]
    # Patched until it no longer matches: judged against the baseline at the base, still refused.
    head, tail = _THREE.split("\nasync def c")
    drifted = head + "\nasync def c(request, entity_id):\n    rows = [e for e in entity_id]\n    return toast(request, rows)\n"
    assert edit_problems(scan({"m.py": drifted}), {"m.py::c"}, before, CFG)
    # Job logic beside one owner call is still a patch.
    assert edit_problems(scan({"m.py": _LOGIC_AND_OWNER_CALL}), {"m.py::share"}, before, CFG)
    # An adapter: argument checks, then one call (to the keep, or to a function both call), its
    # arguments computed and its result subscripted: accepted.
    collapsed = _THREE.split("\nasync def b")[0] + "\nasync def b(request, entity_id):\n" \
        "    return await _add_note(request, entity_id, kind=['list'][0])\n" + "\nasync def c" + tail + _ADAPTER
    assert edit_problems(scan({"m.py": collapsed}), {"m.py::b", "m.py::share"}, before, CFG) == []
    # The keep edited until its copies no longer match it: refused, unless it is an adapter
    # itself (the first step of a collapse) or the copies are.
    keep = "async def a(request, entity_id):\n    return [request, entity_id]\n\nasync def b" + _THREE.split("\nasync def b")[1]
    assert edit_problems(scan({"m.py": keep}), {"m.py::a"}, before, CFG) == [
        "m.py::a was edited apart from its baselined copies m.py::b, m.py::c: make them only call a "
        "(or a function both call), or delete them"]
    mid = "async def a(request, entity_id):\n    return await _add_note(request, entity_id, 'doc')\n\nasync def b" \
        + _THREE.split("\nasync def b")[1]
    assert edit_problems(scan({"m.py": mid}), {"m.py::a"}, before, CFG) == []


def test_an_exempt_place_is_neither_a_copy_nor_a_hit_and_is_free_to_edit():
    found = scan({"m.py": _THREE + _SPLIT}, exempt={"m.py::c", "m.py::share"})
    assert found.groups == [frozenset({"m.py::a", "m.py::b"})] and found.hits == {}
    before = _baseline({"m.py::a", "m.py::b", "m.py::c"}, ["m.py::share"])
    assert edit_problems(found, {"m.py::c", "m.py::share"}, before, CFG, {"m.py::c", "m.py::share"}) == []
    assert edit_problems(found, {"m.py::c", "m.py::share"}, before, CFG) != []


def test_a_comment_docstring_or_local_name_edit_is_not_an_edit_and_a_move_is_found():
    old = wet_guard.body_hashes("m.py", _SPLIT)
    reworded = _SPLIT.replace("    return", '    """Share."""\n    # rounded\n    return').replace("part", "piece")
    assert wet_guard.body_hashes("m.py", reworded) == old
    assert wet_guard.body_hashes("m.py", _SPLIT.replace("/ whole", "/ (whole + 1)")) != old
    assert wet_guard.moves(old, wet_guard.body_hashes("n.py", _SPLIT.replace("share", "split"))) == {
        "n.py::split": "m.py::share"}


def test_a_callee_renamed_in_the_same_change_does_not_edit_its_callers():
    text = "def helper(x):\n    return [x]\n\ndef caller(y):\n    return helper(y) + helper(y + 1)\n"
    old = wet_guard.body_hashes("m.py", text)
    renamed = text.replace("helper", "shared_helper")
    assert wet_guard.edits(old, wet_guard.body_hashes("m.py", renamed), lambda rel: text) == (
        set(), {"m.py::shared_helper": "m.py::helper"})
    # A caller changed beyond the rename is edited.
    more = renamed.replace("y + 1", "y + 2")
    assert wet_guard.edits(old, wet_guard.body_hashes("m.py", more), lambda rel: text)[0] == {"m.py::caller"}


def test_a_new_copy_is_refused_unless_the_baseline_covers_it():
    found = scan({"m.py": _THREE + _SPLIT})
    assert new_problems(found.copies(), found.hits, {"m.py::c", "m.py::share"}, EMPTY, set(), {}, CFG) == [
        "m.py::c is a copy of m.py::a, m.py::b: call m.py::a, delete the copy; if c is the shared function they "
        "collapse into, make m.py::a, m.py::b only call it",
        f"m.py::share is a second money split: call {OWNER['money split']}, delete the copy"]
    covered = _baseline({"m.py::a", "m.py::b", "m.py::c"}, ["m.py::share"])
    assert new_problems(found.copies(), found.hits, {"m.py::c", "m.py::share"}, covered, set(), {}, CFG) == []


def test_each_copy_cluster_is_one_line_naming_the_function_to_keep():
    found = scan({"m.py": _THREE})
    every = {"m.py::a", "m.py::b", "m.py::c"}
    assert new_problems(found.copies(), {}, every, EMPTY, set(), {}, CFG) == [
        "m.py::a, m.py::b, m.py::c are copies of each other: keep m.py::a, make the others only call it"]
    # A job's owner is the one to keep, even when it is the function judged.
    rel, name = OWNER["money split"].split("::")
    owner = scan({rel: _LONG_SPLIT.format(name=name), "z.py": _LONG_SPLIT.format(name="my_split")})
    assert new_problems(owner.copies(), {}, {OWNER["money split"]}, EMPTY, set(), {}, CFG) == [
        f"{OWNER['money split']} are copies of each other and of z.py::my_split: keep {OWNER['money split']}, "
        "make the others only call it"]
    # Mid-collapse: a new shared function beside baselined copies is the one line, and the
    # baselined copies are not refused for it.
    assert new_problems(found.copies(), {}, every, _baseline({"m.py::a", "m.py::b"}), set(), {}, CFG) == [
        "m.py::c is a copy of m.py::a, m.py::b: call m.py::a, delete the copy; if c is the shared function they "
        "collapse into, make m.py::a, m.py::b only call it"]


def test_each_added_baseline_entry_needs_its_own_approval():
    before = _baseline({"m.py::a", "m.py::b"})
    now = {"groups": before["groups"] + [{"members": ["m.py::x", "m.py::y"], "keep": "m.py::x", "approval": "new"}],
           "jobs": {"money split": {"owner": None, "copies": {"m.py::s": "other"}}},
           "exemptions": {"m.py::e": "e is a different flow"}}
    problems, notes = grown_problems(before, now, {})
    assert problems == [] and notes == ["baseline adds m.py::x, m.py::y (approval: new)",
                                        "baseline adds m.py::s as a second money split (approval: other)",
                                        "baseline adds the exemption of m.py::e (not a copy) (approval: e is a different flow)"]
    now["exemptions"]["m.py::e"] = "other"
    assert grown_problems(before, now, {})[0][-1] == \
        "baseline adds the exemption of m.py::e (not a copy) with the approval of another added entry: each entry needs its own"
    now["exemptions"] = {}
    now["jobs"]["money split"]["copies"]["m.py::s"] = "new"
    assert grown_problems(before, now, {})[0] == [
        "baseline adds m.py::x, m.py::y with the approval of another added entry: each entry needs its own",
        "baseline adds m.py::s as a second money split with the approval of another added entry: each entry needs its own"]
    now["jobs"]["money split"]["copies"]["m.py::s"] = "test"
    assert "already in the baseline" in grown_problems(before, now, {})[0][-1]
    now["jobs"]["money split"]["copies"]["m.py::s"] = ""
    assert grown_problems(before, now, {})[0][-1] == "baseline adds m.py::s as a second money split without an approval"


# --- The command, in a scratch repository ------------------------------------------------------

TOML = '''roots = ["."]
exclude = []
baseline = "wet_baseline.json"

[[jobs]]
name = "money split"
owner = "money.py::booked_shares"
predicate = "share_split"
vocabulary = ["round_money", "money_total"]
conversions = ["rate"]
'''
OWNER_SRC = "def booked_shares(parts, take, currency):\n    return [round_money(p * take / money_total(parts), currency) for p in parts]\n"
ROUTES = _ROUTE.format(name="a", field="note", call="add_note", kind="doc") + \
    _ROUTE.format(name="b", field="note", call="add_note", kind="list")
BASELINE = json.dumps({"groups": [{"members": ["routes.py::a", "routes.py::b"], "keep": "routes.py::a",
                                   "approval": "known at the start"}], "jobs": {}, "exemptions": {}})


def _git(repo, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=repo,
                          check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo, files, message="x"):
    for rel, text in files.items():
        path = repo / rel
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--no-verify", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    root = tmp_path / "r"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _commit(root, {"wet_guard.toml": TOML, "money.py": OWNER_SRC, "routes.py": ROUTES, "wet_baseline.json": BASELINE})
    _git(root, "checkout", "-q", "-b", "work")
    return root


def _run(where, *args, engine=ENGINE):
    run = subprocess.run([sys.executable, engine, *args], cwd=where, capture_output=True, text=True)
    return run.returncode, run.stdout, run.stderr


def _edit_b(routes):
    head, tail = routes.split("async def b")
    return head + "async def b" + tail.replace("rows = await api.list_notes(token, entity_id)",
                                               "rows = sorted(await api.list_notes(token, entity_id))")


def test_check_and_diff_pass_on_a_clean_change(repo):
    assert _run(repo, "--check")[0] == 0
    _commit(repo, {"other.py": "def unrelated(x):\n    return x\n"})
    assert _run(repo, "--diff", "main")[0] == 0


def test_diff_refuses_a_new_copy_and_a_new_second_implementation(repo):
    (repo / "notes.py").write_text(_ROUTE.format(name="c", field="body", call="add_note", kind="memo") + _SPLIT)
    _git(repo, "add", "notes.py")
    rc, out, _ = _run(repo, "--diff", "main")
    assert rc == 1
    assert "notes.py::c is a copy of routes.py::a, routes.py::b" in out
    assert "notes.py::share is a second money split: call money.py::booked_shares" in out


def test_diff_refuses_an_edited_copy_and_accepts_one_collapsed_or_only_reworded(repo):
    _commit(repo, {"routes.py": _edit_b(ROUTES)})
    rc, out, err = _run(repo, "--diff", "main")
    assert rc == 1 and "routes.py::b is a baselined copy of routes.py::a: patching a copy is refused" in out
    assert "git fetch origin" in err
    collapsed = ROUTES.split("async def b")[0] + "async def b(request, entity_id):\n    return await a(request, entity_id)\n"
    _commit(repo, {"routes.py": collapsed, "wet_baseline.json": json.dumps(EMPTY)})
    assert _run(repo, "--diff", "main")[0] == 0
    reworded = ROUTES.replace("    token = request", '    """Add a note."""\n    # the session\n    token = request')
    _commit(repo, {"routes.py": reworded, "wet_baseline.json": BASELINE})
    assert _run(repo, "--diff", "main")[0] == 0


def test_diff_lets_a_moved_copy_through(repo):
    _commit(repo, {"routes.py": None, "pages/routes.py": ROUTES,
                   "wet_baseline.json": BASELINE.replace("routes.py::", "pages/routes.py::")})
    assert _run(repo, "--diff", "main")[:2] == (0, "")


def test_diff_skips_what_came_from_origin_main(repo):
    base = _git(repo, "rev-parse", "main")
    _git(repo, "checkout", "-q", "main")
    main = _commit(repo, {"split.py": _SPLIT})
    _git(repo, "update-ref", "refs/remotes/origin/main", main)
    _git(repo, "checkout", "-q", "work")
    _commit(repo, {"split.py": _SPLIT}, "merged from main")
    assert _run(repo, "--diff", base)[0] == 0
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert _run(repo, "--diff", base)[0] == 1


def test_diff_prints_every_added_baseline_entry_and_refuses_a_reused_approval(repo):
    grown = json.loads(BASELINE)
    grown["groups"][0]["members"].append("notes.py::c")
    _commit(repo, {"notes.py": _ROUTE.format(name="c", field="body", call="add_note", kind="memo"),
                   "wet_baseline.json": json.dumps(grown)})
    rc, out, _ = _run(repo, "--diff", "main")
    assert rc == 1 and "approval already in the baseline" in out
    grown["groups"][0]["approval"] = "the memo route stays apart until the memo module moves"
    _commit(repo, {"wet_baseline.json": json.dumps(grown)})
    rc, out, err = _run(repo, "--diff", "main")
    assert rc == 0 and "baseline adds notes.py::c, routes.py::a, routes.py::b (approval: the memo route" in err


def test_only_tracked_or_staged_files_are_read(repo):
    (repo / "scratch.py").write_text(_SPLIT)
    assert _run(repo, "--check")[0] == 0
    _git(repo, "add", "scratch.py")
    assert _run(repo, "--check")[0] == 1


def test_file_mode_honours_the_baseline_and_refuses_an_edited_copy(repo):
    assert _run(repo, "--file", str(repo / "routes.py"))[0] == 0
    (repo / "split.py").write_text(_SPLIT)
    rc, out, _ = _run(repo, "--file", str(repo / "split.py"))
    assert rc == 1 and "split.py::share is a second money split" in out
    (repo / "routes.py").write_text(_edit_b(ROUTES))
    rc, out, _ = _run(repo, "--file", str(repo / "routes.py"))
    assert rc == 1 and "routes.py::b is a baselined copy" in out


def test_file_mode_applies_the_keep_rule(repo):
    keep = ROUTES.replace("async def a(request, entity_id):\n", "async def a(request, entity_id):\n    log(entity_id)\n"
                          "    audit(entity_id, 'note')\n    count(entity_id)\n    trace(request)\n")
    (repo / "routes.py").write_text(keep)
    rc, out, _ = _run(repo, "--file", str(repo / "routes.py"))
    assert rc == 1 and "routes.py::a was edited apart from its baselined copies routes.py::b" in out
    (repo / "routes.py").write_text(ROUTES.replace("    token = request", '    """Add."""\n    token = request'))
    assert _run(repo, "--file", str(repo / "routes.py"))[:2] == (0, "")


def test_file_mode_says_when_a_file_is_not_covered(repo, tmp_path):
    (repo / "wet_guard.toml").write_text(TOML.replace("exclude = []", 'exclude = ["*/vendor/*"]'))
    (repo / "vendor").mkdir()
    (repo / "vendor" / "x.py").write_text(_SPLIT)
    rc, out, err = _run(repo, "--file", str(repo / "vendor" / "x.py"))
    assert (rc, out) == (0, "") and "is not covered" in err
    (tmp_path / "loose.py").write_text(_SPLIT)
    rc, out, err = _run(tmp_path, "--file", str(tmp_path / "loose.py"))
    assert (rc, out) == (0, "") and "is not covered" in err
    rc, out, err = _run(repo, "--file", str(repo / "routes.py"))
    assert rc == 0 and "is not covered" not in err


def test_a_renamed_helper_does_not_refuse_its_baselined_callers(repo):
    _git(repo, "checkout", "-q", "main")
    _commit(repo, {"helpers.py": "def render_notes(rows, entity_id, editable):\n    return [rows, entity_id, editable]\n"})
    _git(repo, "checkout", "-q", "work")
    _git(repo, "merge", "-q", "--ff-only", "main")
    (repo / "helpers.py").write_text((repo / "helpers.py").read_text().replace("render_notes", "show_notes"))
    (repo / "routes.py").write_text(ROUTES.replace("render_notes", "show_notes"))
    assert _run(repo, "--file", str(repo / "routes.py"))[:2] == (0, "")
    _commit(repo, {})
    assert _run(repo, "--diff", "main")[:2] == (0, "")
    # Calling some other existing function instead is an edit.
    (repo / "routes.py").write_text(ROUTES.replace("render_notes", "render_error", 1).replace("show_notes", "x"))
    assert _run(repo, "--file", str(repo / "routes.py"))[0] == 1


def test_a_function_declared_not_a_copy_is_exempt_and_printed(repo, monkeypatch):
    monkeypatch.delenv("WET_BASELINE_ADD", raising=False)
    rc, out, _ = _run(repo, "--exempt", "routes.py::b")
    assert rc == 1 and "needs WET_BASELINE_ADD" in out
    monkeypatch.setenv("WET_BASELINE_ADD", "known at the start")
    assert "already in the baseline" in _run(repo, "--exempt", "routes.py::b")[1]
    monkeypatch.setenv("WET_BASELINE_ADD", "b posts list notes, a different flow")
    assert "nothing to exempt" in _run(repo, "--exempt", "money.py::booked_shares")[1]
    assert _run(repo, "--exempt", "routes.py::b")[:2] == (0, "")
    written = json.loads((repo / "wet_baseline.json").read_text())
    assert written["groups"] == [] and written["exemptions"] == {"routes.py::b": "b posts list notes, a different flow"}
    rc, _, err = _run(repo, "--check")
    assert rc == 0 and "exempt, declared not a copy: routes.py::b" in err
    _commit(repo, {"routes.py": _edit_b(ROUTES)})
    rc, out, err = _run(repo, "--diff", "main")
    assert (rc, out) == (0, "") and "baseline adds the exemption of routes.py::b (not a copy)" in err
    # Without the exemption the same edit is refused.
    _commit(repo, {"wet_baseline.json": BASELINE})
    assert _run(repo, "--diff", "main")[0] == 1


@pytest.mark.parametrize("content", [b"def broken(:\n", b"\xff\xfe not utf-8", b"x = 1\0\n",
                                     b"x = " + b"(" * 300 + b")" * 300 + b"\n"],
                         ids=["syntax", "not-utf8", "null-byte", "too-deep"])
def test_file_mode_skips_a_file_that_does_not_parse(repo, content):
    (repo / "bad.py").write_bytes(content)
    rc, out, err = _run(repo, "--file", str(repo / "bad.py"))
    assert (rc, out) == (0, "") and "skipped bad.py" in err


def test_file_mode_skips_a_broken_symlink(repo):
    (repo / "gone.py").symlink_to(repo / "missing.py")
    assert _run(repo, "--file", str(repo / "gone.py"))[:2] == (0, "")


def test_check_reports_an_unparseable_tracked_file_as_an_error(repo):
    _commit(repo, {"bad.py": "def broken(:\n"})
    rc, out, err = _run(repo, "--check")
    assert (rc, out) == (3, "") and "wet_guard: error:" in err and "bad.py" in err


def test_no_config_exits_clean_without_reading_toml(tmp_path):
    (tmp_path / "x.py").write_text(_SPLIT + _SPLIT.replace("share", "share2"))
    code = f"import sys; sys.path.insert(0, {SCRIPTS!r}); import wet_guard; " \
           f"r = wet_guard.main(['--file', {str(tmp_path / 'x.py')!r}]); print(r, 'tomllib' in sys.modules)"
    run = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True)
    assert run.stdout.split() == ["0", "False"]
    assert _run(tmp_path, "--check")[0] == 0


@pytest.mark.parametrize("toml, error", [
    ('roots = ["missing"]\n', "roots that are not directories: ['missing']"),
    ('exclude = []\n', "roots must be a non-empty list"),
    ('roots = ["."]\nthreshhold = 0.7\n', "unknown settings"),
    ('roots = ["."]\n[[jobs]]\nname = "x"\npredicate = "nope"\n', "unknown predicate"),
    ('roots = ["."]\n[[jobs]]\nname = "x"\npredicate = "dict_shape"\nkeys = ["a"]\nkees = ["b"]\n', "takes"),
    ('roots = ["."]\n[[jobs]]\npredicate = "dict_shape"\n', "needs a name and a predicate"),
    ('roots = ["."]\nthreshold = "high"\n', "threshold must be a number"),
    ('roots = [\n', "wet_guard.toml:"),
])
def test_a_config_mistake_is_one_clear_error(tmp_path, toml, error):
    (tmp_path / "wet_guard.toml").write_text(toml)
    rc, out, err = _run(tmp_path, "--check")
    assert (rc, out) == (3, "") and err.count("\n") == 1 and error in err


def test_git_failures_and_bad_arguments_are_errors_not_wet_code(repo):
    rc, out, err = _run(repo, "--diff", "no-such-ref")
    assert (rc, out) == (3, "") and "git merge-base no-such-ref HEAD failed" in err
    assert _run(repo, "--bogus")[0] == 3


def test_a_root_of_dot_covers_the_whole_repository(tmp_path):
    cfg = load_config(tmp_path, 'roots = ["."]\nexclude = ["*/tests/*"]\n')
    assert cfg.roots == (".",) and cfg.covers("a.py") and cfg.covers("x/y.py") and not cfg.covers("tests/t.py")


def test_the_self_hash_ignores_the_header_comments():
    text = Path(ENGINE).read_text()
    body = text[text.index('"""'):]
    assert wet_guard.self_hash(text) == wet_guard.self_hash("# another header\n\n" + body) == wet_guard.ENGINE_HASH
    assert wet_guard.self_hash(body + "# x\n") != wet_guard.ENGINE_HASH
    assert _run(".", "--self-hash")[1].strip() == wet_guard.ENGINE_HASH


def test_the_cache_is_shared_by_content_and_rebuilt_when_corrupt(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    roots = []
    for name in ("one", "two"):
        root = tmp_path / name
        root.mkdir()
        (root / "wet_guard.toml").write_text(TOML)
        (root / "m.py").write_text(_THREE)
        roots.append(load_config(root))
    calls = []
    real = wet_guard.analyse
    monkeypatch.setattr(wet_guard, "analyse", lambda *a: calls.append(a[0]) or real(*a))
    places = [f.place for f in wet_guard.read_sources(roots[0])[0]]
    assert calls == ["m.py"]
    assert [f.place for f in wet_guard.read_sources(roots[1])[0]] == places and calls == ["m.py"]
    cache = wet_guard.Cache(roots[0]).path
    version = wet_guard.CACHE_VERSION
    for junk in (b"not a pickle", pickle.dumps({"version": version, "entries": {"k": "junk"}}), pickle.dumps([1, 2])):
        cache.write_bytes(junk)
        assert [f.place for f in wet_guard.read_sources(roots[0])[0]] == places
    entries = pickle.loads(cache.read_bytes())["entries"]
    cache.write_bytes(pickle.dumps({"version": version, "entries": {k: (0, [("x",)], {}) for k in entries}}))
    assert [f.place for f in wet_guard.read_sources(roots[0])[0]] == places


def test_old_cache_files_are_removed_and_fresh_ones_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "wet_guard.toml").write_text(TOML)
    (tmp_path / "m.py").write_text(_THREE)
    folder = tmp_path / "cache" / "wet_guard"
    folder.mkdir(parents=True)
    old, fresh, stray = folder / "old.pickle", folder / "fresh.pickle", folder / "x.123.tmp"
    for path in (old, fresh, stray):
        path.write_bytes(b"x")
    stale = time.time() - (wet_guard.CACHE_DAYS + 1) * 86400
    os.utime(old, (stale, stale))
    os.utime(stray, (stale, stale))
    wet_guard.read_sources(load_config(tmp_path))
    assert not old.exists() and not stray.exists() and fresh.exists()


def test_one_file_is_quick_on_the_repository_and_on_a_pathological_file(tmp_path, monkeypatch):
    wet_guard.read_sources(CFG)  # warm
    started = time.monotonic()
    wet_guard.file_problems(CFG, "celerp/services/money.py")
    assert time.monotonic() - started < 3
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    (tmp_path / "wet_guard.toml").write_text(TOML)
    (tmp_path / "many.py").write_text("".join(_ROUTE.format(name=f"r{i}", field="note", call="add_note", kind=str(i))
                                              for i in range(1500)))
    cfg = load_config(tmp_path)
    started = time.monotonic()
    _, problems, _ = wet_guard.file_problems(cfg, "many.py")
    assert len(problems) == 1 and len(problems[0]) < 1000
    assert problems[0].endswith("and 1490 more are copies of each other: keep many.py::r0, make the others only call it")
    assert len(wet_guard.scan(cfg).groups) == 1
    assert time.monotonic() - started < 20


def test_excluded_paths_and_other_files_are_not_read():
    assert CFG.covers("celerp/services/money.py")
    assert not CFG.covers("celerp/tests/test_x.py")
    assert not CFG.covers("default_modules/celerp-x/migrations/v1.py")
    assert not CFG.covers("tests/test_x.py")
    assert not CFG.covers("celerp/readme.md")


def test_a_baseline_of_another_shape_is_an_error():
    with pytest.raises(GuardError, match="not a baseline"):
        load_baseline(CFG, json.dumps({"jobs": {"money split": {"copies": ["a.py::x"]}}}))
