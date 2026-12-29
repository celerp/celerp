"""A recorded original the authority rejected does not stand, so a return of the same type whose
dates meet its own is filed meanwhile. The return page of the rejected one then says that other
return is already filed and covers these dates, and still offers its record form to correct the
held submission. Stating the rejected original accepted there must not leave two returns of one
type standing as submitted over the same dates: the correction is refused, or the person is asked
to reconcile the contradiction first."""
import html

from test_l10n_c_backup_lifecycle import (code_config, real_engine, real_client, zz_modules, data_dir,  # noqa: F401
                                          ui_client, post, ui)
from test_l10n_c_backup_lifecycle import (_authority, _calendar, _entered, _fields, _form_of, _page,  # noqa: F401
                                          _prepared_at, _record_page, _recorded, _recorded_company, _recording,
                                          _shown, _lock, MANUAL_RETURN)


async def test_a_rejected_original_stated_accepted_never_stands_beside_the_return_filed_over_its_dates(
        code_config, real_engine, real_client, zz_modules, data_dir, _authority, monkeypatch, ui_client):
    company = await _recorded_company(real_engine, real_client, "zzPH")
    quarter = MANUAL_RETURN
    await _prepared_at(real_client, company, quarter)
    rejected = await _recorded(real_client, company, quarter, "Q-REF", outcome="rejected")
    # the module's calendar now also offers September on its own; it is filed and accepted
    _calendar(monkeypatch, "zzPH", rows=[{"period": "2026-09", "start": "2026-09-01", "end": "2026-09-30"}])
    month = f"{quarter.rsplit('/', 1)[0]}/2026-09"
    await _prepared_at(real_client, company, month)
    r = await post(real_client, company, f"{month}/record",
                   _recording(await _shown(real_client, company, month), "M-REF", kind="filed"))
    assert r.status_code == 200 and r.json()["result"] == "new", r.text[:300]
    before = await _shown(real_client, company, quarter)
    assert not before["submitted"] and before["refusal"]["message_key"] == "tax_return.err_overlap", before["refusal"]
    assert await _lock(real_engine, company["company_id"]) == "2026-09-30"

    page = (await ui(company, "GET", _page(quarter))).text
    assert "already filed and covers these dates" in html.unescape(page)
    form = _form_of(page)
    assert form, "the page offers no record form"
    r = await _record_page(company, quarter, _entered(_fields(form), "Q-REF", target=rejected))
    assert r.status_code == 200, r.text[:300]

    standing = {p: (await _shown(real_client, company, p))["submitted"] for p in (quarter, month)}
    assert not all(standing.values()), f"two returns of one type stand as submitted over the same dates: {standing}"
