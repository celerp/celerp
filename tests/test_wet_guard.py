# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""One job, one function: the source holds no copy and no second implementation of a job
beyond tests/wet_baseline.json, the baseline holds nothing the source no longer does, and
each detector catches a copy written with a different body while letting a caller of the
owner through."""

from __future__ import annotations

import dataclasses
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

import wet_guard  # noqa: E402
from shipped_sources import APP_ROOTS, REPO  # noqa: E402
from wet_guard import check_problems, compare, grown_problems, load_baseline, load_config, touched_problems  # noqa: E402

# The repository's own jobs, so every fixture also proves this repository's registry.
CFG = load_config(REPO)
OWNER = {job.name: job.owner for job in CFG.jobs}


def scan(sources):
    return wet_guard.scan(CFG, sources)


def scan_with_owners(sources):
    """``sources`` beside a stand-in for each job's owner, as the whole repository has them."""
    owners = {}
    for owner in filter(None, OWNER.values()):
        rel, name = owner.split("::")
        owners[rel] = owners.get(rel, "") + f"def {name}(*args):\n    return {name!r}, args\n"
    return scan({**owners, **sources})


def test_the_source_has_no_wet_code_beyond_the_baseline():
    problems = check_problems(compare(wet_guard.scan(CFG), load_baseline(CFG), CFG), CFG)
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
_SPLIT_REMAINDER = '''
def spread(amount, n, currency):
    out = [round_money(amount, currency) for _ in range(n)]
    out[-1] += amount - money_total(out)
    return out
'''
_SPLIT_CALLER = '''
def share(parts, take, currency):
    return booked_shares(parts, take, currency)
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
_REFUSAL = '''
def problem(key, text, **params):
    return {"message": text, "message_key": key, "params": params}
'''
_REFUSAL_CALLER = '''
def problem(key, text, **params):
    return refusal(key, text, **params)
'''
_REFUSED = '''
def _refused(status, key, message, **params):
    return HTTPException(status_code=status, detail=refusal(key, message, **params))
'''
_NAMED_REFUSAL = '''
def _not_found(entity_id):
    return HTTPException(status_code=404, detail=refusal("x.not_found", "Not found", id=entity_id))
'''


@pytest.mark.parametrize("source, job", [
    (_SPLIT, "money split"),
    (_SPLIT_REMAINDER, "money split"),
    (_LOT, "lot cost division"),
    (_ROUND, "money rounding"),
    (_ROUND_BUILTIN, "money rounding"),
    (_PAGES, "page following"),
    (_PAGES_HAS_MORE, "page following"),
    (_REFUSAL, "refusal shape"),
    (_REFUSED, "refusal exception"),
], ids=["ratio", "remainder", "lot-cost", "quantize", "round", "offset", "has-more", "refusal-dict",
        "refused-factory"])
def test_a_second_implementation_written_differently_is_caught(source, job):
    assert list(_hits(source).values()) == [job]


@pytest.mark.parametrize("source", [_SPLIT_CALLER, _ROUND_CALLER, _REFUSAL_CALLER, _NAMED_REFUSAL,
                                    "def pct(part, whole):\n    return round_money(part * 100 / whole, 'USD')\n"],
                         ids=["calls-booked-shares", "calls-round-places", "calls-refusal", "one-named-refusal",
                              "percent"])
def test_a_caller_of_the_owner_or_another_job_is_not_a_hit(source):
    assert _hits(source) == {}


def test_the_owner_and_what_it_holds_are_not_hits():
    owner_rel, owner_name = OWNER["money split"].split("::")
    source = f"def {owner_name}(amount, parts, whole, currency):\n" \
             "    def part(p):\n        return round_money(amount * p / whole, currency)\n" \
             "    return [part(p) for p in parts]\n"
    assert scan({owner_rel: source}).hits == {}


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


def test_an_identical_body_is_a_group_at_any_size():
    source = "def a(x):\n    return x + LIMIT\ndef b(y):\n    return y + LIMIT\ndef c(y):\n    return y + FLOOR\n"
    assert scan({"m.py": source}).groups == [frozenset({"m.py::a", "m.py::b"})]


def test_interface_declarations_are_not_copies():
    source = "class Port:\n    def read(self):\n        \"\"\"Read.\"\"\"\n        raise NotImplementedError\n" \
             "    def write(self, x):\n        raise NotImplementedError()\n" \
             "    def close(self):\n        ...\n    def flush(self):\n        pass\n    def size(self):\n        \"\"\"Size.\"\"\"\n"
    assert scan({"m.py": source}).groups == []


_THREE = _ROUTE.format(name="a", field="note", call="add_note", kind="doc") + \
    _ROUTE.format(name="b", field="note", call="add_note", kind="list") + \
    _ROUTE.format(name="c", field="note", call="add_note", kind="memo")


def _baseline(members, copies=()):
    return {"groups": [{"members": sorted(members), "keep": "m.py::a", "approval": "test"}],
            "jobs": {"money split": {"owner": OWNER["money split"], "approval": "test", "copies": list(copies)}}
            if copies else {}}


def test_the_baseline_only_shrinks():
    found = scan_with_owners({"m.py": _THREE})
    assert check_problems(compare(found, _baseline({"m.py::a", "m.py::b", "m.py::c"}), CFG), CFG) == []
    # A new copy joins the group: refused.
    assert check_problems(compare(found, _baseline({"m.py::a", "m.py::b"}), CFG), CFG)
    # A copy deleted: the entry no longer matches and must shrink.
    smaller = scan_with_owners({"m.py": _THREE.split("\nasync def c")[0]})
    problems = check_problems(compare(smaller, _baseline({"m.py::a", "m.py::b", "m.py::c"}), CFG), CFG)
    assert problems == ["baseline entry no longer matches, delete it (--write-baseline): m.py::c"]


def test_a_new_second_implementation_and_a_stale_one_both_fail():
    found = scan_with_owners({"m.py": _SPLIT})
    assert check_problems(compare(found, _baseline(set(), ["m.py::share"]) | {"groups": []}, CFG), CFG) == []
    assert check_problems(compare(found, {"groups": [], "jobs": {}}, CFG), CFG) == [
        f"m.py::share is a second money split: fix {OWNER['money split']}, delete the copy (not in the baseline)"]
    gone = scan_with_owners({"m.py": _SPLIT_CALLER})
    assert check_problems(compare(gone, _baseline(set(), ["m.py::share"]) | {"groups": []}, CFG), CFG) == [
        "baseline copy of money split no longer matches, delete it (--write-baseline): m.py::share"]


def test_writing_the_baseline_drops_freely_and_adds_only_with_an_approval(tmp_path, monkeypatch):
    cfg = dataclasses.replace(CFG, root=tmp_path)
    found = scan_with_owners({"m.py": _SPLIT + _THREE})
    assert wet_guard.write_baseline(found, load_baseline(cfg, ""), None, cfg)
    assert not cfg.baseline_path.exists()
    assert wet_guard.write_baseline(found, load_baseline(cfg, ""), "approved in writing", cfg) == []
    written = json.loads(cfg.baseline_path.read_text())
    assert written["jobs"]["money split"]["copies"] == ["m.py::share"]
    assert [g["approval"] for g in written["groups"]] == ["approved in writing"]
    smaller = scan_with_owners({"m.py": _SPLIT_CALLER + _THREE})
    assert wet_guard.write_baseline(smaller, load_baseline(cfg), None, cfg) == []
    assert json.loads(cfg.baseline_path.read_text())["jobs"] == {}


def test_a_change_that_touches_a_copy_without_deleting_it_is_refused():
    found = scan({"m.py": _SPLIT + _THREE})
    assert touched_problems(found, {"m.py::b"}, CFG) == [
        "m.py::b is a copy of m.py::a, m.py::c: fix the owner (m.py::a), delete the copy"]
    assert touched_problems(found, {"m.py::share"}, CFG) == [
        f"m.py::share is a second money split: fix {OWNER['money split']}, delete the copy"]
    assert touched_problems(scan({"m.py": _SPLIT_CALLER}), {"m.py::share"}, CFG) == []


def test_a_baseline_entry_added_without_an_approval_is_refused():
    before = {"groups": [], "jobs": {}}
    now = _baseline({"m.py::a", "m.py::b"})
    assert grown_problems(before, now) == []
    now["groups"][0].pop("approval")
    assert grown_problems(before, now) == ["baseline grew without an approval: ['m.py::a', 'm.py::b']"]


def test_one_file_is_checked_against_the_rest_with_the_baseline_honoured():
    rest = _ROUTE.format(name="a", field="note", call="add_note", kind="doc")
    edited = _ROUTE.format(name="b", field="body", call="add_note", kind="list") + _SPLIT
    functions = scan({"m.py": rest, "n.py": edited}).functions
    empty = {"groups": [], "jobs": {}}
    assert wet_guard.file_problems("n.py", functions, empty, CFG) == [
        "n.py::b is a copy of m.py::a: call one shared function, delete the copy",
        f"n.py::share is a second money split: fix {OWNER['money split']}, delete the copy"]
    listed = {"groups": [{"members": ["m.py::a", "n.py::b"]}],
              "jobs": {"money split": {"copies": ["n.py::share"]}}}
    assert wet_guard.file_problems("n.py", functions, listed, CFG) == []
    assert wet_guard.file_problems("m.py", functions, empty, CFG) == [
        "m.py::a is a copy of n.py::b: call one shared function, delete the copy"]


def test_a_repository_without_a_config_is_not_checked(tmp_path):
    (tmp_path / "x.py").write_text(_SPLIT + _SPLIT.replace("share", "share2"))
    assert wet_guard.main(["--file", str(tmp_path / "x.py")]) == 0


@pytest.mark.parametrize("text, error", [
    ('roots = ["a"]\nthreshhold = 0.7\n', "unknown settings"),
    ('roots = ["a"]\n[[jobs]]\nname = "x"\npredicate = "nope"\n', "unknown predicate"),
    ('roots = ["a"]\n[[jobs]]\nname = "x"\npredicate = "dict_shape"\nkeys = ["a"]\nkees = ["b"]\n', "takes"),
])
def test_a_config_mistake_is_an_error_not_a_silent_pass(tmp_path, text, error):
    with pytest.raises(ValueError, match=error):
        load_config(tmp_path, text)


def test_excluded_paths_and_other_files_are_not_read():
    assert CFG.covers("celerp/services/money.py")
    assert not CFG.covers("celerp/tests/test_x.py")
    assert not CFG.covers("default_modules/celerp-x/migrations/v1.py")
    assert not CFG.covers("tests/test_x.py")
    assert not CFG.covers("celerp/readme.md")
