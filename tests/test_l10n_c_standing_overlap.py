"""At most one return of a type stands as submitted over any date, whatever write would make one
stand: a filing, a submission recorded from elsewhere, the correction of a recorded outcome (on the
page, over the API, in a company written from a portable copy), the Operations outcome action and
the authority's answer. Each row states the original return's state, what was filed meanwhile over
which dates, and the verdict the rule gives: a write that would make a second return stand over a
shared date is refused whole (409 ``err_overlap`` naming the return that stands, nothing written);
one that makes no such pair is taken. Adjacent periods share no date. A correction that takes a
filing out of standing is never refused for overlap."""
import html
import re

import pytest
from sqlalchemy import text

from test_l10n_c_backup_lifecycle import (code_config, real_engine, real_client, zz_modules, data_dir,  # noqa: F401
                                          ui_client, post, ui)
from test_l10n_c_backup_lifecycle import (_authority, _calendar, _entered, _fields, _form_of, _ops, _page,  # noqa: F401
                                          _prepared_at, _record_page, _recorded, _recorded_company, _recording,
                                          _recovery, _return_copy, _run, _shown, _submission, _lock, MANUAL_RETURN,
                                          RETURN)

# the original return is the third quarter (2026-07-01..09-30); the other return of its type, by date relation
_OTHER = {
    "equal": ("2026-Q3B", "2026-07-01", "2026-09-30"),
    "inside": ("2026-09", "2026-09-01", "2026-09-30"),
    "containing": ("2026-JS", "2026-06-01", "2026-09-30"),
    "partial": ("2026-SO", "2026-09-15", "2026-10-15"),
    "adjacent": ("2026-10", "2026-10-01", "2026-10-31"),
}
_PATH = {"zzPH": MANUAL_RETURN, "zzES": RETURN}  # zzPH records with no operation, zzES opens one at the answer

# correct a recorded outcome: (route, country, the original's outcome -> stated, other's state, relation, refused)
_CORRECTIONS = [
    *[("api", "zzPH", "rejected", "accepted", "standing", rel, rel != "adjacent") for rel in _OTHER],
    ("api", "zzPH", "rejected", "accepted", "rejected", "inside", False),
    ("api", "zzPH", "rejected", "accepted", "absent", None, False),
    *[(route, country, "rejected", "accepted", other, "inside", other == "standing")
      for route, country in (("api", "zzES"), ("page", "zzPH"), ("copy", "zzPH"), ("copy", "zzES"))
      for other in ("standing", "rejected")],
    # out of standing: never refused for overlap, and the other return is then filed
    *[(route, "zzPH", "accepted", "rejected", "waiting", rel, False)
      for route in ("api", "page") for rel in ("inside", "partial")],
]


def _path(path: str, period: str) -> str:
    return f"{path.rsplit('/', 1)[0]}/{period}"


def _entity(path: str) -> str:
    _, rtype, period = path.rsplit("/", 2)
    return f"tax_return:{rtype}:{period}"


async def _effects(real_engine, company_id, *paths) -> dict:
    """What a write leaves, read straight from storage: each return's ledger events and stored
    submissions, every operation row and the lock."""
    async with real_engine.connect() as c:
        out = {}
        for p in paths:
            out[p] = (await c.execute(text("SELECT count(*) FROM ledger WHERE company_id=:c AND entity_id=:e"),
                                      {"c": company_id, "e": _entity(p)})).scalar_one(), \
                (await c.execute(text("SELECT state::text FROM projections WHERE company_id=:c AND entity_id=:e"),
                                 {"c": company_id, "e": _entity(p)})).scalar_one_or_none()
    return {"returns": out, "operations": [tuple(o) for o in await _ops(real_engine, company_id)],
            "lock": await _lock(real_engine, company_id)}


async def _standing(real_client, company, *paths) -> dict:
    return {p: (await _shown(real_client, company, p))["submitted"] for p in paths}


def _text(r) -> str:
    """The page's body as read, for a failure message."""
    return re.sub(r"<[^>]+>|\s+", " ", html.unescape(r.text.split("<body", 1)[-1]))[:1500]


def _overlap_refused(r, period: str) -> bool:
    detail = r.json().get("detail") if r.status_code == 409 else None
    return isinstance(detail, dict) and detail.get("message_key") == "tax_return.err_overlap" \
        and (detail.get("params") or {}).get("period") == period


@pytest.mark.parametrize("route,country,was,stated,other,rel,refused", _CORRECTIONS,
                         ids=[f"correct-{r}-{c}-{w}-to-{s}-other-{o}-{rel}" for r, c, w, s, o, rel, _ in _CORRECTIONS])
async def test_no_write_makes_two_returns_of_a_type_stand(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, ui_client,
        route, country, was, stated, other, rel, refused):
    company = await _recorded_company(real_engine, real_client, country)
    original = _PATH[country]
    await _prepared_at(real_client, company, original)
    held = await _recorded(real_client, company, original, "Q-REF", outcome=was)
    period, start, end = _OTHER[rel or "inside"]
    _calendar(monkeypatch, country, rows=[{"period": period, "start": start, "end": end}])
    meanwhile = _path(original, period)
    await _prepared_at(real_client, company, meanwhile)
    if other in ("standing", "rejected"):
        await _recorded(real_client, company, meanwhile, "M-REF", outcome="accepted" if other == "standing" else "rejected")
    elif other == "waiting":
        # refused while the original stands over a shared date
        r = await post(real_client, company, f"{meanwhile}/record",
                       _recording(await _shown(real_client, company, meanwhile), "M-REF", kind="filed"))
        assert _overlap_refused(r, original.rsplit("/", 1)[1]), r.text[:300]
    if route == "copy":
        company = await _return_copy(real_engine, real_client, company, country=country)
    cid = company["company_id"]
    before = await _effects(real_engine, cid, original, meanwhile)
    standing = await _standing(real_client, company, original, meanwhile)
    assert standing == {original: was == "accepted", meanwhile: other == "standing"}, standing

    if route == "page":
        form = _form_of((await ui(company, "GET", _page(original))).text)
        assert form, "the page offers no record form"
        r = await _record_page(company, original, _entered(_fields(form), "Q-REF", target=held, outcome=stated))
        assert r.status_code == 200, r.text[:300]
        assert ("already filed and covers these dates" in html.unescape(r.text)) is refused, _text(r)
    else:
        r = await post(real_client, company, f"{original}/record",
                       _recording(await _shown(real_client, company, original), "Q-REF", outcome=stated,
                                  kind="filed", target=held))
        if refused:
            assert _overlap_refused(r, period), r.text[:300]
        else:
            assert r.status_code == 200 and r.json()["result"] == "updated", r.text[:300]
            # the answer reads the return as the write left it, as the page will read it next
            assert r.json()["refusal"] == (await _shown(real_client, company, original))["refusal"], r.text[:300]

    after = await _effects(real_engine, cid, original, meanwhile)
    if refused:
        assert after == before, "a refused correction wrote something"
        assert await _standing(real_client, company, original, meanwhile) == standing
        return
    assert await _standing(real_client, company, original, meanwhile) == {
        original: stated == "accepted", meanwhile: other == "standing"}
    # a first acceptance locks the books through the original's end, never back
    assert after["lock"] == (max(before["lock"] or "", "2026-09-30") if stated == "accepted"
                             else before["lock"]), (before["lock"], after["lock"])
    if other == "waiting":
        r = await post(real_client, company, f"{meanwhile}/record",
                       _recording(await _shown(real_client, company, meanwhile), "M-REF", kind="filed"))
        assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
        assert await _standing(real_client, company, original, meanwhile) == {original: False, meanwhile: True}


# a new submission over an original's dates: (door, the original's state, relation, refused)
_NEW = [
    *[("record", "accepted", rel, rel != "adjacent") for rel in ("equal", "inside", "containing", "partial", "adjacent")],
    ("record", "rejected", "inside", False),
    ("file", "accepted", "inside", True),
    ("file", "accepted", "adjacent", False),
    ("file", "rejected", "inside", False),
]


@pytest.mark.parametrize("door,was,rel,refused", _NEW, ids=[f"new-{d}-over-{w}-{rel}" for d, w, rel, _ in _NEW])
async def test_a_new_submission_never_stands_beside_a_return_standing_over_its_dates(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, door, was, rel, refused):
    company = await _recorded_company(real_engine, real_client, "zzES")
    cid = company["company_id"]
    await _prepared_at(real_client, company, RETURN)
    await _recorded(real_client, company, RETURN, "Q-REF", outcome=was)
    period, start, end = _OTHER[rel]
    _calendar(monkeypatch, "zzES", rows=[{"period": period, "start": start, "end": end}])
    other = _path(RETURN, period)
    await _prepared_at(real_client, company, other)
    before = await _effects(real_engine, cid, RETURN, other)
    if door == "record":
        r = await post(real_client, company, f"{other}/record",
                       _recording(await _shown(real_client, company, other), "M-REF", kind="filed"))
    else:
        _, r = await _submission(real_client, company, "file", other,
                                 reconciled=(await _recovery(real_client, company, other))["fingerprint"])
        before = await _effects(real_engine, cid, RETURN, other)  # the prepare _submission makes is no submission
    if refused:
        assert _overlap_refused(r, RETURN.rsplit("/", 1)[1]), r.text[:300]
        assert await _effects(real_engine, cid, RETURN, other) == before
    else:
        assert r.status_code == 200, r.text[:300]
    assert await _standing(real_client, company, RETURN, other) == {RETURN: was == "accepted", other: not refused}


# an operation's answer settles only an open submission, which stands already: (door, answer)
_SETTLE = [(door, answer) for door in ("operations", "authority") for answer in ("accepted", "rejected")]


@pytest.mark.parametrize("door,answer", _SETTLE, ids=[f"settle-{d}-{a}" for d, a in _SETTLE])
async def test_an_answer_to_an_open_filing_never_makes_a_second_return_stand(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, door, answer):
    import celerp_l10n_zzes.compliance as zzes

    company = await _recorded_company(real_engine, real_client, "zzES")
    period, start, end = _OTHER["inside"]
    _calendar(monkeypatch, "zzES", rows=[{"period": period, "start": start, "end": end}])
    other = _path(RETURN, period)
    zzes.SCRIPT.update({"send": "timeout", "query": "timeout"})
    _, r = await _submission(real_client, company, "file", RETURN,
                             reconciled=(await _recovery(real_client, company, RETURN))["fingerprint"])
    assert r.status_code == 200, r.text[:300]
    op = r.json()["operation_id"]
    await _run()
    if door == "operations":
        await _run(24 * 60 + 1)
    await _prepared_at(real_client, company, other)
    attempt = _recording(await _shown(real_client, company, other), "M-REF", kind="filed")
    r = await post(real_client, company, f"{other}/record", attempt)
    assert _overlap_refused(r, RETURN.rsplit("/", 1)[1]), r.text[:300]  # an open filing stands
    if door == "operations":
        zzes.SCRIPT.clear()
        r = await post(real_client, company, f"/compliance/operations/{op}/outcome", {"state": answer, "reference": "A-1"})
        assert r.status_code == 200, r.text[:300]
        again = await post(real_client, company, f"/compliance/operations/{op}/outcome",
                           {"state": "accepted" if answer == "rejected" else "rejected", "reference": "A-2"})
        assert again.status_code == 409 and again.json()["detail"]["message_key"] == "compliance.outcome_not_unknown"
    else:
        zzes.SCRIPT.update({"query": answer})
        assert await _run(2) == 1
    assert await _standing(real_client, company, RETURN, other) == {RETURN: answer == "accepted", other: False}
    r = await post(real_client, company, f"{other}/record",
                   _recording(await _shown(real_client, company, other), "M-REF", kind="filed"))
    if answer == "accepted":
        assert _overlap_refused(r, RETURN.rsplit("/", 1)[1]), r.text[:300]
    else:
        assert r.status_code == 200, r.text[:300]
    assert await _standing(real_client, company, RETURN, other) == {RETURN: answer == "accepted",
                                                                     other: answer == "rejected"}
