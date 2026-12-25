# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""Express (Thailand): the native backup Express writes (one `.5` file) and a zip of the company
folder, read as the company's books. Every expected figure is stated by hand from the synthetic
company the fixture builds (tests/fixtures/express/build.py), never taken from the reader's output."""

from __future__ import annotations

import io
import random
import shutil
import struct
import subprocess
import zipfile
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from celerp.importers.adapters.base import MigrationDecisions, ScanError
from celerp.importers.schema import CIFMode, CoverageClass
from fixtures.express import build
from fixtures.manager_io.support import artifact
from migration_support import assert_rebuilds_from_ledger, maker, posting_choices_from, real_engine  # noqa: F401 - fixture
from test_migration_e2e import _maps, _passing, _projections, migrate
from ui.i18n import refusal_text, t

FULL = MigrationDecisions(mode=CIFMode.FULL_HISTORY)
JAN, FEB = build.PERIOD_ENDS
BACKUP = "SIAMPAPER.5"

# Each account's balance as GLBAL keeps it (summed over departments and jobs), zero balances left out.
OPENING = {"1110": Decimal("15000.00"), "1120": Decimal("50000.00"), "1140": Decimal("20000.00"),
           "3100": Decimal("-85000.00")}
CLOSING = {
    JAN: {"1110": Decimal("15000.00"), "1120": Decimal("60700.00"), "1140": Decimal("25000.00"),
          "1150": Decimal("350.00"), "2110": Decimal("-5350.00"), "2120": Decimal("-700.00"),
          "3100": Decimal("-85000.00"), "4100": Decimal("-10000.00")},
    FEB: {"1110": Decimal("15000.00"), "1120": Decimal("60700.00"), "1130": Decimal("2140.00"),
          "1140": Decimal("22000.00"), "1150": Decimal("350.00"), "2110": Decimal("-5350.00"),
          "2120": Decimal("-840.00"), "3100": Decimal("-85000.00"), "4100": Decimal("-12000.00"),
          "5100": Decimal("3000.00")},
}


# ── Helpers ───────────────────────────────────────────────────────────────────

def _artifact(tmp_path, data: bytes, name: str = BACKUP):
    path = tmp_path / name
    path.write_bytes(data)
    return artifact(path)


def _adapter():
    from celerp.importers.adapters.express.adapter import ExpressAdapter

    return ExpressAdapter()


def _tables(tmp_path, data: bytes, name: str = BACKUP) -> dict:
    return _adapter().read_tables(_artifact(tmp_path, data, name))


def _book(tmp_path, data: bytes | None = None, name: str = BACKUP):
    from celerp.importers.adapters.express.book import read_express

    return read_express(_tables(tmp_path, build.backup() if data is None else data, name))


def _empty(**tables) -> dict:
    """Every table the mapping reads, present and empty but for `tables`."""
    from celerp.importers.adapters.express import mapping

    return {**dict.fromkeys(mapping.FIELDS, []), **tables}


def _refused(call, *args) -> str:
    """What a read refuses with: a named refusal, never another error."""
    with pytest.raises(ScanError) as refused:
        call(*args)
    return str(refused.value)


def _walk(data: bytes) -> dict[str, bytes]:
    """The files of an Express backup, as one read with its own Holding unpacks them."""
    from celerp.importers import tabular
    from celerp.importers.adapters.express import container

    return container.walk(data, tabular.Holding(0, ScanError(t("migration.err_file_too_large"))))


def _nonzero(balances: dict) -> dict:
    return {k: v for k, v in balances.items() if v}


def _moved(book, after: date, upto: date) -> dict:
    out: dict[str, Decimal] = {}
    for j in book.journals:
        if after < j.date <= upto:
            for ln in j.lines:
                out[ln.account] = out.get(ln.account, Decimal(0)) + ln.amount
    return _nonzero(out)


def _journal(book, key: str):
    [found] = [j for j in book.journals if j.key == key]
    return found


def _lines(journal) -> list[tuple[str, Decimal]]:
    return sorted((ln.account, ln.amount) for ln in journal.lines)


def _dbf(*specs: str, records: list[dict], deleted: set[int] = frozenset(), name: str = "TEST") -> bytes:
    return build.dbf(build._t(name, " ".join(specs), records, deleted=set(deleted)))


def _read_dbf(data: bytes, table: str = "TEST") -> list[dict]:
    from celerp.importers import tabular
    from celerp.importers.adapters.express import dbf

    return dbf.read(data, table, tabular.Holding(0, AssertionError("held past MAX_HELD")))


# ── LZW (Unix compress) ───────────────────────────────────────────────────────

def _sample(n: int = 200_000) -> bytes:
    """Text runs mixed with noise: long enough to reach 12-bit codes and fill the table."""
    rng = random.Random(7)
    words = [b"paper ", b"\xe0\xb8\x81\xe0\xb8\xb2\xe0\xb8\xa3", b"A4-80G ", b"1130", b"\x00\x00\x00"]
    out = bytearray()
    while len(out) < n:
        out += rng.choice(words) if rng.random() < 0.7 else bytes([rng.randrange(256)])
    return bytes(out[:n])


@pytest.mark.skipif(shutil.which("gzip") is None, reason="gzip reads .Z streams")
def test_lzw_encode_decodes_with_gzip():
    from celerp.importers.adapters.express import lzw

    data = _sample()
    stream = lzw.encode(data)
    assert stream[:3] == b"\x1f\x9d\x8c"
    assert subprocess.run(["gzip", "-dc"], input=stream, capture_output=True, check=True).stdout == data
    assert lzw.decode(stream, len(data)) == data
    # A stream that clears its table part way, as compress does when the ratio falls.
    assert lzw.decode(build.compress(data, clear_after=900), len(data)) == data
    assert lzw.decode(lzw.encode(b""), 0) == b""


def test_lzw_decode_stops_at_declared_size():
    from celerp.importers.adapters.express import lzw

    # 65 66 then code 257 ("AB") three times: "ABABABAB", eight bytes.
    assert lzw.decode(build.pack([65, 66, 257, 257, 257]), 5) == b"ABABA"
    # Once the declared size is out, nothing after it is read: not even an invalid code.
    assert lzw.decode(build.pack([65, 66, 257, 500]), 4) == b"ABAB"
    with pytest.raises(ValueError):
        lzw.decode(build.pack([65, 66, 257, 500]), 6)
    with pytest.raises(ValueError):
        lzw.decode(build.pack([300]), 1)
    with pytest.raises(ValueError):
        lzw.decode(b"\x1f\x8b\x08" + build.compress(b"hello")[3:], 5)
    with pytest.raises(ValueError):
        lzw.decode(build.compress(b"hello world"), 20)
    # A gzip magic on an otherwise good stream, and flags without block mode or past 12 bits.
    good = build.compress(b"hello")
    with pytest.raises(ValueError, match="not a compress stream"):
        lzw.decode(b"\x1f\x8b" + good[2:], 5)
    for flags in (0x0C, 0x8D):
        with pytest.raises(ValueError, match="flags"):
            lzw.decode(good[:2] + bytes([flags]) + good[3:], 5)


# ── The .5 container ──────────────────────────────────────────────────────────

def test_express_container_walk_synthetic():
    from celerp.importers.adapters.express import container

    members = build.members()
    found = _walk(build.backup())
    assert list(found) == list(members)
    assert found == members
    assert "DB_VER.REF" in build.STORED and found["DB_VER.REF"] == b"1.94"


def test_express_container_refuses_truncated_entry():
    from celerp.importers.adapters.express import container

    data = build.backup()
    offsets = dict((n, a) for a, n in build.entries(data))
    last = list(offsets)[-1]
    assert _refused(_walk, b"112\0" + data[4:]) == t("migration.err_express_not_backup")
    # The last entry's payload runs past the end of the file.
    assert _refused(_walk, data[:-3]) == t("migration.err_express_entry", name=last)
    # The last entry's header runs past the end of the file.
    assert _refused(_walk, data[:offsets[last] + 100]) == t("migration.err_express_entry", name=last)
    # ... and stops before its sizes.
    assert _refused(_walk, data[:offsets[last] + 60]) == t("migration.err_express_entry", name=last)
    assert _refused(_walk, build.set_entry(data, "GLACC.DBF", 0x5A, b"Z")) == t(
        "migration.err_express_method", name="GLACC.DBF", method="Z")
    # An entry whose stream decodes short of its declared size.
    size = len(build.members()["GLACC.DBF"])
    longer = build.set_entry(data, "GLACC.DBF", 0x46, struct.pack("<I", size + 100))
    assert _refused(_walk, longer) == t("migration.err_express_entry", name="GLACC.DBF")
    # A damaged stream: the first code after the magic is past any the table holds.
    at = offsets["GLACC.DBF"] + build.ENTRY_HEAD + 3
    damaged = data[:at] + b"\xff\xff" + data[at + 2:]
    assert _refused(_walk, damaged) == t("migration.err_express_entry", name="GLACC.DBF")


def test_express_backup_files_differing_only_by_case_refused():
    """Express names its files the DOS way, where letter case does not count: a backup holding
    two files whose names differ only by case is refused naming the second, never read with one
    of them dropped."""
    from celerp.importers.adapters.express import container

    data = build.backup(files={"glacc.dbf": build.members()["GLACC.DBF"]})
    assert _refused(_walk, data) == t("migration.err_express_entry", name="glacc.dbf")


def test_express_container_files_past_the_held_limit_refused(monkeypatch):
    """Files that each pass the ratio check but together unpack past the held limit are refused as
    too large, never as a damaged file."""
    from celerp.importers import tabular
    from celerp.importers.adapters.express import container

    members = build.members()
    monkeypatch.setattr(tabular, "MAX_HELD", sum(map(len, members.values())) - 1)
    assert _refused(_walk, build.backup()) == t("migration.err_file_too_large")


def test_express_records_holding_past_the_held_limit_refused(tmp_path, monkeypatch):
    """The files fit the held limit, but the records read from them hold more: the read is charged
    by what it builds and refused as too large."""
    from celerp.importers import tabular

    monkeypatch.setattr(tabular, "MAX_HELD", sum(map(len, build.members().values())) + 1)
    assert _refused(_tables, tmp_path, build.backup()) == t("migration.err_file_too_large")


# ── DBF tables ────────────────────────────────────────────────────────────────

def test_dbf_reads_types_cnd_lb_cp874():
    data = _dbf("NAME:C20", "QTY:N10.2", "DAY:D8", "OK:L1", "AMT:B8.2", records=[
        {"NAME": "เงินสด", "QTY": Decimal("12.50"), "DAY": date(2026, 1, 15), "OK": True, "AMT": Decimal("0.1")},
        {"NAME": "gone", "QTY": Decimal(1), "DAY": None, "OK": False, "AMT": Decimal(1)},
        {"NAME": "", "QTY": None, "DAY": None, "OK": None, "AMT": Decimal("-1234.56")},
        {"NAME": "", "QTY": None, "DAY": None, "OK": None, "AMT": 0.1 + 0.2 - 0.3},
    ], deleted={1})
    assert _read_dbf(data) == [
        {"NAME": "เงินสด", "QTY": Decimal("12.50"), "DAY": date(2026, 1, 15), "OK": True, "AMT": Decimal("0.1")},
        {"NAME": "", "QTY": None, "DAY": None, "OK": None, "AMT": Decimal("-1234.56")},
        # Float residue, whose shortest text is an exponent, reads as places: zero cents.
        {"NAME": "", "QTY": None, "DAY": None, "OK": None, "AMT": Decimal("0")},
    ]
    # dBASE III tables (no backlink area) read the same way.
    plain = build.dbf(build._t("PLAIN", "NAME:C10", [{"NAME": "ok"}], version=0x03, codepage=0))
    assert _read_dbf(plain, "PLAIN") == [{"NAME": "ok"}]


def test_dbf_refuses_length_mismatch():
    good = _dbf("NAME:C10", records=[{"NAME": "a"}, {"NAME": "b"}])
    assert _refused(_read_dbf, good[:-2] + b"\x1a") == t("migration.err_express_dbf_length", table="TEST")
    assert _refused(_read_dbf, good + b"\0") == t("migration.err_express_dbf_length", table="TEST")
    odd = build.dbf(build.Table("TEST", [build.Field("CODE", "Q", 4)], [{"CODE": b"abcd"}]))
    assert _refused(_read_dbf, odd) == t("migration.err_express_dbf_type", table="TEST", field="CODE", type="Q")
    # 0xDB has no character in cp874: refused, never read as a replacement character.
    bad = _dbf("NAME:C10", records=[{"NAME": "a"}, {"NAME": b"ab\xdb"}])
    assert _refused(_read_dbf, bad) == t("migration.err_express_dbf_text", table="TEST", record=2, field="NAME")
    one = _dbf("NAME:C10", records=[{"NAME": "a"}])
    length = t("migration.err_express_dbf_length", table="TEST")
    # Not a table Express writes, or too short to hold a header.
    assert _refused(_read_dbf, b"\x8b" + one[1:]) == length
    assert _refused(_read_dbf, one[:8]) == length
    # A field descriptor that runs past the header's end.
    cut = struct.pack("<B3BIHH20x", 0x03, 126, 2, 28, 0, 42, 11) + b"NAME" + b"\0" * 6 + b"\x1a"
    assert _refused(_read_dbf, cut) == length
    # A record longer than its fields add up to, the file sized to match.
    wide = bytearray(one[:-1] + b" \x1a")
    struct.pack_into("<H", wide, 10, 12)
    assert _refused(_read_dbf, bytes(wide)) == length


def test_dbf_bad_logical_or_double_refused_with_field():
    for spec, raw in (("OK:L1", b"X"), ("AMT:B8.2", struct.pack("<d", float("inf"))),
                      ("AMT:B8.2", struct.pack("<d", float("nan")))):
        data = _dbf("CODE:C2", spec, records=[{"CODE": "a"}, {"CODE": "b", spec.split(":")[0]: raw}])
        assert _refused(_read_dbf, data) == t("migration.err_express_dbf_text", table="TEST", record=2,
                                              field=spec.split(":")[0]), raw


def test_dbf_bad_date_refused_with_field():
    assert _read_dbf(_dbf("DAY:D8", records=[{"DAY": b"00000000"}, {"DAY": b"        "}])) == [
        {"DAY": None}, {"DAY": None}]
    for raw in (b"2569AB01", b"25691301", b"25690100", b"25690230", b"2569 1 1", b"2569+1+1"):
        data = _dbf("CODE:C2", "DAY:D8", records=[{"CODE": "a", "DAY": date(2026, 1, 1)}, {"CODE": "b", "DAY": raw}])
        assert _refused(_read_dbf, data) == t("migration.err_express_dbf_date", table="TEST", record=2,
                                              field="DAY"), raw


def test_dbf_write_reads_back_and_refuses_what_it_cannot_hold(tmp_path):
    from celerp.importers.adapters.express import dbf

    fields = [dbf.Field("NAME", "C", 12), dbf.Field("QTY", "N", 10, 2), dbf.Field("DAY", "D", 8),
              dbf.Field("OK", "L", 1), dbf.Field("AMT", "B", 8, 2)]
    rows = [
        {"NAME": "เงินสด", "QTY": Decimal("-12.50"), "DAY": date(2399, 12, 31), "OK": True, "AMT": Decimal("0.10")},
        {"NAME": "", "QTY": None, "DAY": None, "OK": None, "AMT": Decimal("-1234.56")},
        {"NAME": "x" * 12, "QTY": Decimal("9999999.99"), "DAY": date(1900, 1, 1), "OK": False, "AMT": Decimal(0)},
    ]
    path = tmp_path / "TEST.DBF"
    dbf.write(path, fields, rows, updated=date(2026, 1, 31))
    assert _read_dbf(path.read_bytes()) == rows

    bad = {
        "NAME": ("中", "cp874"), "QTY": (Decimal("12345678.90"), "wide"), "DAY": (date(2400, 1, 1), "2399"),
        "OK": ("Y", "boolean"), "AMT": (Decimal("1.005"), "decimals"),
    }
    for field, (value, word) in bad.items():
        path.unlink(missing_ok=True)
        with pytest.raises(ValueError, match=f"record 2 field {field}: .*{word}"):
            dbf.write(path, fields, [rows[0], {**rows[0], field: value}], updated=date(2026, 1, 31))
        assert not path.exists()
    for value, word in ((Decimal("1.111"), "decimals"), (Decimal("NaN"), "finite"), (Decimal("9" * 40), "wide")):
        with pytest.raises(ValueError, match=word):
            dbf.encode(fields[1], value)
    with pytest.raises(ValueError, match="long"):
        dbf.encode(fields[0], "x" * 13)
    with pytest.raises(ValueError, match="finite"):
        dbf.encode(fields[4], None)
    for value in (Decimal("99999999999999.99"), Decimal("1E+15")):
        with pytest.raises(ValueError, match="double"):
            dbf.encode(fields[4], value)
    for field in (dbf.Field("CODE", "Q", 4), dbf.Field("ELEVENCHARS", "C", 4), dbf.Field("", "C", 4)):
        with pytest.raises(ValueError, match="cannot be written"):
            dbf.write(path, [field], [], updated=date(2026, 1, 31))


def test_express_container_write_walks_back(tmp_path):
    from celerp.importers.adapters.express import container

    members = build.members()
    path = tmp_path / "OUT.5"
    container.write(path, build.COMPANY_THAI, members, stamp=build.MTIME)
    data = path.read_bytes()
    assert _walk(data) == members
    assert data[0x12:0x12 + 10] == build.COMPANY_THAI.encode("cp874")[:10]
    found = dict((name, at) for at, name in build.entries(data))
    assert list(found) == list(members)
    # A file packing would not make smaller is kept as it is, as Express keeps DB_VER.REF.
    assert data[found["DB_VER.REF"] + 0x5A:found["DB_VER.REF"] + 0x5B] == b"N"
    assert data[found["GLACC.DBF"] + 0x5A:found["GLACC.DBF"] + 0x5B] == b"Y"
    with pytest.raises(ValueError):
        container.write(path, "x", {"N" * 50: b""}, stamp=0)


def test_express_buddhist_dates_converted(tmp_path):
    assert _read_dbf(_dbf("DAY:D8", records=[{"DAY": b"25690115"}, {"DAY": b"20260115"}, {"DAY": None}])) == [
        {"DAY": date(2026, 1, 15)}, {"DAY": date(2026, 1, 15)}, {"DAY": None}]
    book = _book(tmp_path)
    bill = book.documents["P:RR6901"]
    assert (bill.date, bill.due) == (date(2026, 1, 15), None)
    assert _journal(book, "J:JV6902").date == date(2026, 2, 5)


@pytest.mark.parametrize("rate, codes", [(Decimal("7.00"), {"VAT 7%"}), (Decimal("0"), set())])
def test_express_company_vat_rate_is_its_tax_code(rate, codes):
    """The company's VAT rate is a tax code even before any document charges it; a company
    without VAT has none."""
    from celerp.importers.adapters.express.book import read_express

    assert set(read_express(_empty(ISINFO=[{"THINAM": "X", "VATRAT": rate}])).tax_codes) == codes


def test_express_account_group_unknown_refused():
    """An account in a group Express does not define refuses the books, naming the account and group."""
    from celerp.importers.adapters.express.book import read_express

    tables = _empty(ISINFO=[{"THINAM": "X", "VATRAT": Decimal("7")}],
                    GLACC=[{"ACCNUM": "9100", "ACCNAM": "Odd", "GROUP": "9", "STATUS": ""}])
    with pytest.raises(ScanError) as refused:
        read_express(tables)
    assert str(refused.value) == t("migration.err_express_account_group", account="9100", group="9")


# ── Reading the books ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_express_backup_to_book_and_reconciles(real_engine, monkeypatch, tmp_path):
    """The backup reads into the books stated here; the trial balances are GLBAL's own figures,
    and the backup migrates through the real runner with every reconciliation check passing;
    replaying the ledger gives back the records stored."""
    book = _book(tmp_path)
    assert (book.source_system, book.company_name, book.base) == ("express", build.COMPANY_THAI, "THB")
    accounts = book.accounts
    assert set(accounts) == {"1110", "1120", "1130", "1140", "1150", "2110", "2120", "3100", "4100", "5100", "5200"}
    assert {c: a.account_type for c, a in accounts.items() if c in ("1110", "2110", "3100", "4100", "5100")} == {
        "1110": "asset", "2110": "liability", "3100": "equity", "4100": "revenue", "5100": "expense"}
    assert (accounts["1110"].name, accounts["1120"].control) == ("เงินสด", "bank")
    assert [c for c, a in accounts.items() if not a.active] == ["5200"]

    contacts = book.contacts
    assert {n: c.roles for n, c in contacts.items()} == {
        "บริษัท ก้าวหน้าการพิมพ์": {"customer"}, "Bangkok Office Supply": {"customer"},
        "Chiang Mai Paper Mill": {"supplier"}}
    assert (contacts["บริษัท ก้าวหน้าการพิมพ์"].tax_id, contacts["Chiang Mai Paper Mill"].phone) == (
        "0105560000011", "053-222-333")
    assert {c: i.price for c, i in book.items.items()} == {"A4-80G": Decimal("80"), "PEN-BL": Decimal("5")}
    assert book.stock["A4-80G"] == (Decimal("300"), Decimal("15000"))
    assert book.stock["PEN-BL"] == (Decimal("1400"), Decimal("7000"))
    assert set(book.locations) == {"MAIN", "WH2"}
    assert {n: tc.rate for n, tc in book.tax_codes.items()} == {"VAT 7%": Decimal("7")}

    assert sorted(j.key for j in book.journals) == ["J:IV6901", "J:IV6902", "J:JV6902", "J:RE6901", "J:RR6901"]
    assert _lines(_journal(book, "J:RE6901")) == [("1120", Decimal("10700")), ("1130", Decimal("-10700"))]
    [cost] = [ln for ln in _journal(book, "J:JV6902").lines if ln.account == "5100"]
    assert cost.tracking == {"Department": "Wholesale", "Job": "J0001"}
    assert book.tracking == {"Department", "Job"}

    docs = book.documents
    assert {k: (d.doc_type, d.contact, d.total, d.tax_total, d.amount_due) for k, d in docs.items()} == {
        "S:IV6901": ("invoice", "บริษัท ก้าวหน้าการพิมพ์", Decimal("10700"), Decimal("700"), Decimal("0")),
        "S:IV6902": ("invoice", "Bangkok Office Supply", Decimal("2140"), Decimal("140"), Decimal("2140")),
        "P:RR6901": ("bill", "Chiang Mai Paper Mill", Decimal("5350"), Decimal("350"), Decimal("5350")),
    }
    first = docs["S:IV6901"]
    assert (first.date, first.due, first.reference) == (date(2026, 1, 10), date(2026, 2, 9), "PO-77")
    assert [(ln.item, ln.quantity, ln.unit_price, ln.net) for ln in first.lines] == [
        ("A4-80G", Decimal("100"), Decimal("80"), Decimal("8000")),
        ("PEN-BL", Decimal("400"), Decimal("5"), Decimal("2000"))]
    assert {(t.code, t.amount) for ln in first.lines for t in ln.taxes} == {
        ("VAT 7%", Decimal("560")), ("VAT 7%", Decimal("140"))}
    assert [(ln.discount, ln.net) for ln in docs["S:IV6902"].lines] == [(Decimal("20"), Decimal("2000"))]

    assert _nonzero(book.trial_balances[build.OPENED]) == OPENING
    assert {d: _nonzero(tb) for d, tb in book.trial_balances.items() if d != build.OPENED} == CLOSING
    for end in build.PERIOD_ENDS:
        tb = book.trial_balances[end]
        assert _nonzero({a: tb.get(a, 0) - OPENING.get(a, 0) for a in {*OPENING, *tb}}) == _moved(
            book, build.OPENED, end), end

    # The trial balances are what GLBAL states, not a sum of the journals: a GLBAL that moves
    # 100 more in January than the journals shows in the books, for reconciliation to find.
    tables = build.company()
    for row in tables["GLBAL"].records:
        if (row["ACCNUM"], row["DEPCOD"], row["JOBCOD"]) == ("1110", "", ""):
            row["DEBIT1"] = Decimal(100)
        if (row["ACCNUM"], row["DEPCOD"], row["JOBCOD"]) == ("3100", "", ""):
            row["CREDIT1"] = Decimal(100)
    shifted = _book(tmp_path, build.backup(tables))
    assert (shifted.trial_balances[JAN]["1110"], shifted.trial_balances[FEB]["3100"]) == (
        Decimal("15100.00"), Decimal("-85100.00"))

    run, rejected = await migrate(real_engine, build.backup(), BACKUP, {"mode": "full_history"}, monkeypatch, tmp_path)
    assert rejected == []
    _passing(run)
    keys = {r["key"] for r in run.reconciliation["rows"] if r["check"] == "trial_balance_at"}
    assert {"1120@2026-02-28", "4100@2026-02-28", "5100@2026-02-28"} <= keys
    # IV6902's 500 off 2,500 lands as the 20% Celerp's line keeps, its total the 2,000 Express states.
    maps = {m.source_external_id: m.target_entity_id for m in await _maps(real_engine, run)
            if m.target_entity_type == "doc"}
    [pens] = (await _projections(real_engine, run, "doc"))[maps["S:IV6902"]]["line_items"]
    assert (pens["quantity"], pens["unit_price"], pens["discount_pct"], pens["line_total"]) == (500, 5, 20, 2000)
    await assert_rebuilds_from_ledger(real_engine, run.company_id)


async def test_express_finishes_once_retained_earnings_is_chosen(real_engine, monkeypatch, tmp_path):
    """Express names no account as retained earnings (its account names are typed by the user), so
    finishing asks for it as for any source that does not say: nothing is chosen for it, finishing
    without it is refused naming it, and finishing with it activates the company."""
    from celerp.models.company import Company
    from celerp.models.migration import MigrationRun
    from celerp.services import migrations
    from celerp.services.posting_readiness import readiness

    run, _ = await migrate(real_engine, build.backup(), BACKUP, {"mode": "full_history"}, monkeypatch, tmp_path)
    _passing(run)
    async with maker(real_engine)() as s:
        roles = {row["role"]: row for row in await readiness(s, run.company_id)}
        retained = roles["retained_earnings"]
        assert (retained["required"], retained["current"], retained["controls"], retained["preselect"]) == (
            True, None, [], None)
        choices = posting_choices_from(list(roles.values()))
        without = {"roles": {r: c for r, c in choices["roles"].items() if r != "retained_earnings"},
                   "add_accounts": [a for a in choices["add_accounts"] if a["role"] != "retained_earnings"]}
        with pytest.raises(migrations.MigrationError) as refused:
            await migrations.finalize(s, await s.get(MigrationRun, run.id), without)
        assert refusal_text(refused.value.detail) == t("posting.choose_accounts_for", roles="Retained earnings")
    async with maker(real_engine)() as s:
        await migrations.finalize(s, await s.get(MigrationRun, run.id), choices)
    async with maker(real_engine)() as s:
        assert (await s.get(Company, run.company_id)).is_active


def test_express_zip_folder_same_book_as_backup(tmp_path):
    from celerp.importers.adapters.registry import detect_adapter

    zipped = build.folder_zip()
    with zipfile.ZipFile(_artifact(tmp_path, zipped, "SIAMPAPER.zip").path) as z:
        assert build.FOLDER + "glbal.dbf" in z.namelist()
    assert _book(tmp_path, zipped, "SIAMPAPER.zip") == _book(tmp_path)
    for data, name in ((build.backup(), BACKUP), (zipped, "SIAMPAPER.zip")):
        found = detect_adapter([_artifact(tmp_path, data, name)])
        assert found is not None and found.key == "express", name


def test_express_zip_without_glacc_refused(tmp_path):
    for missing in ("GLACC.DBF", "ISINFO.DBF"):
        data = build.folder_zip(files={missing: None})
        assert _refused(_tables, tmp_path, data, "Other.zip") == t("migration.err_express_not_folder"), missing
        assert not _adapter().detect([_artifact(tmp_path, data, "Other.zip")]).matched


def test_express_zip_with_two_files_of_one_name_refused(tmp_path):
    """Two files whose names differ only in case are two company folders in one zip: refused."""
    data = build.folder_zip(files={"glacc.dbf": build.members()["GLACC.DBF"]}, lower=())
    assert _refused(_tables, tmp_path, data, "Two.zip") == t("migration.err_express_not_folder")
    assert not _adapter().detect([_artifact(tmp_path, data, "Two.zip")]).matched


def test_express_detects_one_file_only(tmp_path):
    backup = _artifact(tmp_path, build.backup())
    assert _adapter().detect([backup]).matched
    assert not _adapter().detect([backup, backup]).matched


def test_express_zip_tables_past_the_held_limit_refused(tmp_path, monkeypatch):
    """Tables that each pass the ratio check but together unpack past the held limit are refused as
    too large by the read's one Holding, before the table that crosses it is unpacked."""
    from celerp.importers import tabular

    data = build.folder_zip()
    with zipfile.ZipFile(_artifact(tmp_path, data, "SIAMPAPER.zip").path) as z:
        tables = [i for i in z.infolist() if i.filename.upper().endswith(".DBF")]
    held = sum(i.file_size for i in tables)
    monkeypatch.setattr(tabular, "MAX_HELD", held - 1)
    assert _refused(_tables, tmp_path, data, "SIAMPAPER.zip") == t("migration.err_file_too_large")


def test_express_zip_directory_past_the_budget_refused_unopened(tmp_path, monkeypatch):
    """A zipped company folder whose directory would take more than opening it may hold is refused
    by name from its end records, before zipfile builds an entry for any member."""
    from celerp.importers import tabular
    from celerp.importers.adapters.express import adapter as express_adapter

    def unopened(*args, **kwargs):
        raise AssertionError("the zip was opened")

    data = build.folder_zip()
    monkeypatch.setattr(tabular, "ZIP_METADATA_BUDGET", 100)
    monkeypatch.setattr(express_adapter.zipfile, "ZipFile", unopened)
    assert _refused(_tables, tmp_path, data, "SIAMPAPER.zip") == t("migration.err_file_too_large")


def test_express_zip_whose_tables_do_not_unpack_refused_as_no_company_folder(tmp_path):
    """Every member stored with a compression method zipfile does not know: refused as not a
    company folder, never a server error."""
    data = bytearray(build.folder_zip())
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as z:
        locals_, start = [i.header_offset for i in z.infolist()], z.start_dir
    for offset in locals_:
        struct.pack_into("<H", data, offset + 8, 99)
    at = data.find(b"PK\x01\x02", start)
    while at != -1:
        struct.pack_into("<H", data, at + 10, 99)
        at = data.find(b"PK\x01\x02", at + 46)
    assert _refused(_tables, tmp_path, bytes(data), "SIAMPAPER.zip") == t("migration.err_express_not_folder")


def test_express_zip_ratio_bomb_refused(tmp_path, monkeypatch):
    """A member that inflates past the shared ratio limit is refused by name before it is opened."""
    from celerp.importers import tabular

    name = build.FOLDER + "STCRD.DBF"
    data = build.folder_zip(files={"STCRD.DBF": bytes(4_000_000)})
    with zipfile.ZipFile(_artifact(tmp_path, data, "SIAMPAPER.zip").path) as z:
        info = z.getinfo(name)
        assert info.file_size > tabular.MAX_RATIO * info.compress_size
    opened: list[str] = []
    real_open = zipfile.ZipFile.open

    def recording(self, member, *args, **kwargs):
        opened.append(member if isinstance(member, str) else member.filename)
        return real_open(self, member, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", recording)
    assert _refused(_tables, tmp_path, data, "SIAMPAPER.zip") == t("migration.err_express_member_too_large",
                                                                   name=name)
    assert name not in opened


def test_express_unmapped_tables_in_coverage(tmp_path):
    from celerp.importers.adapters.express import mapping

    tables = build.company()
    tables["OEXTRA"] = build._t("OEXTRA", "CODE:C4", [{"CODE": "a"}, {"CODE": "b"}])
    manifest = _adapter().build_manifest([_artifact(tmp_path, build.backup(tables))], FULL)
    rows = {r.source_type: r for r in manifest.coverage}
    unmapped = {"FAMAS": 1, "OEXTRA": 2}
    assert not set(unmapped) & set(mapping.TABLES)
    for table, count in unmapped.items():
        row = rows[table]
        assert (row.count, row.coverage_class) == (count, mapping.COVERAGE.get(table, CoverageClass.UNCLASSIFIED))
        assert row.coverage_class != CoverageClass.MAPPED
    assert "GLACC" not in rows and "GLJNLIT" not in rows


def test_inactive_accounts_with_a_balance_import_active_named_with_their_balance(tmp_path):
    """An account the source marks inactive that still holds a balance imports active, and the
    coverage row names it with its balance; an inactive account holding nothing stays inactive."""
    from celerp.importers.adapters.exports.bundle import INACTIVE, INACTIVE_NOTE

    tables = build.company()
    for r in tables["GLACC"].records:
        if r["ACCNUM"] in ("1110", "2120"):
            r["STATUS"] = "I"
    names = {r["ACCNUM"]: r["ACCNAM"] for r in tables["GLACC"].records}
    manifest = _adapter().build_manifest([_artifact(tmp_path, build.backup(tables))], FULL)
    row = next(r for r in manifest.coverage if r.source_type == INACTIVE)
    assert (row.count, row.coverage_class) == (2, CoverageClass.MAPPED_WITH_LOSS)
    assert row.note == t(INACTIVE_NOTE, accounts=f"1110 {names['1110']} (฿15,000.00), 2120 {names['2120']} (-฿840.00)")
    active = {a.code: a.is_active for a in manifest.bundle.accounts}
    assert {code: active[code] for code in ("1110", "2120", "5200", "1120")} == {
        "1110": True, "2120": True, "5200": False, "1120": True}


def test_express_records_the_book_does_not_carry_counted(tmp_path):
    """The two files that are not tables, a VAT register entry of no document and stock of an
    item not in the stock list each show in the coverage with their count."""
    from celerp.importers.adapters.express import mapping

    tables = build.company()
    tables["ISVAT"].records.append({**tables["ISVAT"].records[0], "DOCNUM": "IV9999"})
    tables["STLOC"].records.append({**tables["STLOC"].records[0], "STKCOD": "GONE-01"})
    manifest = _adapter().build_manifest([_artifact(tmp_path, build.backup(tables))], FULL)
    counts = {r.source_type: r.count for r in manifest.coverage}
    assert {k: counts.get(k) for k in (mapping.OTHER_FILE, mapping.UNMATCHED_VAT, mapping.UNKNOWN_ITEM_STOCK)} == {
        mapping.OTHER_FILE: len(build.EXTRAS), mapping.UNMATCHED_VAT: 1, mapping.UNKNOWN_ITEM_STOCK: 1}


def test_express_controls_are_the_party_and_tax_lines_only(tmp_path):
    """Each document's journal marks the account moving its total as the receivable or payable
    and the one moving its tax as tax; the sales, purchase and cost accounts stay plain."""
    book = _book(tmp_path)
    assert {c: a.control for c, a in book.accounts.items()} == {
        "1110": None, "1120": "bank", "1130": "receivable", "1140": None, "1150": "tax", "2110": "payable",
        "2120": "tax", "3100": None, "4100": None, "5100": None, "5200": None}


def test_express_document_without_a_journal_reads_with_lines_on_no_account(tmp_path):
    """An invoice Express never posted to the ledger keeps its lines, on no account, and no journal."""
    tables = build.company()
    for name in ("GLJNL", "GLJNLIT"):
        tables[name].records = [r for r in tables[name].records if r["VOUCHER"] != "IV6902"]
    build.close(tables)
    doc = _book(tmp_path, build.backup(tables)).documents["S:IV6902"]
    assert doc.journal is None and doc.lines and {ln.account for ln in doc.lines} == {""}


@pytest.mark.parametrize("table, row", [
    ("APTRN", {"SUPCOD": "S001"}),                 # a purchase bill numbered like the sales invoice
    ("ARTRN", {"RECTYP": "5"}),                    # another receivable record of the invoice's number
])
def test_express_number_used_by_two_records_is_refused(tmp_path, table, row):
    """Express names a document's journal and stock lines by its number alone: a second record
    numbered IV6901 leaves nothing to say whose they are, so the backup is refused, not split."""
    from celerp.importers.adapters.express.book import SOURCE_NAME

    tables = build.company()
    first = tables["ARTRN"].records[0]
    tables[table].records.append({**{k: v for k, v in first.items() if k in tables[table].records[0]}, **row})
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_source_record_number_repeated", source=SOURCE_NAME, number="IV6901")


def test_express_receipt_line_of_another_record_type_settles_nothing(tmp_path):
    """Receipt RE6901's line names IV6901 as a record of another type than a sales invoice: it is
    not taken to pay the invoice, and the coverage counts it."""
    from celerp.importers.adapters.express import mapping

    tables = build.company()
    tables["ARRCPIT"].records[0]["RECTYP"] = "5"
    data = build.backup(tables)
    assert not _journal(_book(tmp_path, data), "J:RE6901").settles
    manifest = _adapter().build_manifest([_artifact(tmp_path, data)], FULL)
    assert {r.source_type: r.count for r in manifest.coverage}.get(mapping.UNMATCHED_SETTLEMENT) == 1


def test_express_lines_take_the_one_account_their_journal_books_the_sale_on(tmp_path):
    """Each invoice's journal books its sale on one account: its lines carry it and the coverage
    lists no guessed account."""
    from celerp.importers.adapters.express import mapping

    book = _book(tmp_path)
    assert {ln.account for ln in book.documents["S:IV6901"].lines} == {"4100"}
    manifest = _adapter().build_manifest([_artifact(tmp_path, build.backup())], FULL)
    assert mapping.LINE_ACCOUNT_UNSTATED not in {r.source_type for r in manifest.coverage}


def test_express_lines_of_a_journal_booking_two_accounts_are_mapped_with_loss(tmp_path):
    """IV6902's journal books its sale on two accounts, and Express states no account per line:
    the lines take the larger one, and the coverage lists the invoice as mapped with loss."""
    from celerp.importers.adapters.express import mapping

    tables = build.company()
    [sale] = [r for r in tables["GLJNLIT"].records if r["VOUCHER"] == "IV6902" and r["ACCNUM"] == "4100"]
    sale["AMOUNT"] = Decimal(1500)
    tables["GLJNLIT"].records.append({**sale, "ACCNUM": "5100", "AMOUNT": Decimal(500)})
    build.close(tables)
    data = build.backup(tables)
    assert {ln.account for ln in _book(tmp_path, data).documents["S:IV6902"].lines} == {"4100"}
    manifest = _adapter().build_manifest([_artifact(tmp_path, data)], FULL)
    row = next(r for r in manifest.coverage if r.source_type == mapping.LINE_ACCOUNT_UNSTATED)
    assert (row.count, row.coverage_class, row.note) == (
        1, CoverageClass.MAPPED_WITH_LOSS, t(mapping.LINE_ACCOUNT_NOTE))


# ── The one mapping, read both ways ──────────────────────────────────────────

def test_express_mapping_round_trip(tmp_path):
    from celerp.importers.adapters.express.book import read_express, write_tables

    book = _book(tmp_path)
    assert read_express(write_tables(book)) == book
    smaller = build.company()
    smaller["APMAS"].records = []
    smaller["APTRN"].records = []
    smaller["GLACC"].records.append({**smaller["GLACC"].records[0], "ACCNUM": "1160", "ACCNAM": "ลูกหนี้อื่น"})
    other = _book(tmp_path, build.backup(smaller))
    assert other != book
    assert read_express(write_tables(other)) == other


def test_express_new_company_round_trip(tmp_path):
    """A company with no balances and no documents yet writes and reads back as itself."""
    import dataclasses

    from celerp.importers.adapters.express.book import read_express, write_tables

    book = read_express(write_tables(dataclasses.replace(_book(tmp_path), trial_balances={}, documents={},
                                                         journals=[], aged={})))
    assert (book.trial_balances, book.documents, book.aged) == ({}, {}, {})
    assert read_express(write_tables(book)) == book


def test_express_written_periods_follow_on(tmp_path):
    """Each written period begins the day after the last one ends; past the books' last period
    end, the year's remaining periods end month by month. A year of more than twelve period ends
    is not an Express year."""
    import dataclasses
    from datetime import timedelta

    from celerp.importers.adapters.express.book import write_tables

    book = _book(tmp_path)
    [periods] = write_tables(book)["ISPRD"]
    assert periods["BEG1"] == build.OPENED + timedelta(days=1)
    assert [periods[f"END{n}"] for n in (1, 2, 3, 12)] == [*build.PERIOD_ENDS, date(2026, 3, 31), date(2026, 12, 31)]
    for n in range(2, 13):
        assert periods[f"BEG{n}"] == periods[f"END{n - 1}"] + timedelta(days=1), n
    ends = {date(2026, 1, 1) + timedelta(days=d): {} for d in range(13)}
    with pytest.raises(ValueError, match="13 period ends"):
        write_tables(dataclasses.replace(book, trial_balances={build.OPENED: {}, **ends}))


def test_express_writer_refuses_a_field_the_table_does_not_hold():
    from celerp.importers.adapters.express.book import _row

    with pytest.raises(KeyError, match="GLACC has no field"):
        _row("GLACC", ACCNUM="1110", NOSUCH="x")


def test_module_api_reexports_express_format():
    from celerp.importers.adapters import express
    from celerp.importers.adapters.exports import book as book_records
    from celerp.importers.adapters.express import book as express_book
    from celerp.modules import api

    for name in ("Book", "Account", "Contact", "Item", "StockHolding", "TaxCode", "DocLine", "Document",
                 "GLLine", "GLJournal"):
        assert getattr(api, name) is getattr(book_records, name), name
    assert api.read_express is express_book.read_express and api.write_tables is express_book.write_tables
    for module in ("mapping", "dbf", "container", "lzw"):
        assert getattr(api, module) is getattr(express, module), module


def test_module_api_reexports_every_book_field_type():
    """A module builds a Book from celerp.modules.api alone: every record type a field of a
    re-exported record holds (inside lists, dicts and optionals too), and the helper that
    builds a line's taxes, is re-exported as the same object."""
    import dataclasses
    import typing

    from celerp.importers.adapters.exports import book as book_records
    from celerp.modules import api

    seen: set[type] = set()

    def walk(tp):
        for arg in typing.get_args(tp):
            walk(arg)
        if dataclasses.is_dataclass(tp) and tp not in seen:
            seen.add(tp)
            for hint in typing.get_type_hints(tp).values():
                walk(hint)

    walk(api.Book)
    assert {"Book", "DocLine", "LineTax"} <= {tp.__name__ for tp in seen}
    for tp in seen:
        assert getattr(api, tp.__name__, None) is tp, tp.__name__
    assert api.one_tax is book_records.one_tax


# ── Every source fact has a disposition ──────────────────────────────────────

def _journal_header(voucher: str, day: date) -> dict:
    return {"JNLTYP": "JV", "VOUDAT": day, "VOUCHER": voucher, "DESCRP": "", "DOCSTAT": " "}


def test_express_journal_lines_without_their_journal_refused(tmp_path):
    """Two January journals that cancel out (cash to sales and back) leave every balance as it
    was. With their GLJNL headers gone and their GLJNLIT lines left, the lines belong to no
    journal: the backup is refused naming the vouchers, never read with the lines dropped."""
    tables = build.company()
    tables["GLJNL"].records += [_journal_header(v, date(2026, 1, 20)) for v in ("JX1", "JX2")]
    tables["GLJNLIT"].records += (build._lines("JX1", ("1110", 100, "", ""), ("4100", -100, "", ""))
                                  + build._lines("JX2", ("4100", 100, "", ""), ("1110", -100, "", "")))
    build.close(tables)
    whole = _book(tmp_path, build.backup(tables))
    assert {"J:JX1", "J:JX2"} <= {j.key for j in whole.journals}
    tables["GLJNL"].records = [r for r in tables["GLJNL"].records if r["VOUCHER"] not in ("JX1", "JX2")]
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_journal_lines_orphan", vouchers="JX1, JX2")


def test_express_two_customers_of_one_name_refused(tmp_path):
    """C002 given C001's name but its own tax ID is a second customer, still owing 2,140 on
    IV6902 while C001 owes nothing. Celerp keys a contact by name, so the two cannot be kept
    apart: the backup is refused naming both codes, never read as one customer owing 2,140.
    A supplier of that name with another tax ID is refused the same way; one with the same tax
    ID is the same company both selling and buying, one contact with both roles."""
    name = "บริษัท ก้าวหน้าการพิมพ์"
    tables = build.company()
    second = tables["ARMAS"].records[1]
    second.update(PRENAM="บริษัท", CUSNAM="ก้าวหน้าการพิมพ์", TAXID="0105560000099")
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_contact_name_shared", name=name, codes="C001, C002")

    tables = build.company()
    supplier = tables["APMAS"].records[0]
    supplier.update(PRENAM="บริษัท", SUPNAM="ก้าวหน้าการพิมพ์", TAXID="0105560000099")
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_contact_name_shared", name=name, codes="C001, S001")

    supplier["TAXID"] = "0105560000011"
    book = _book(tmp_path, build.backup(tables))
    assert book.contacts[name].roles == {"customer", "supplier"}
    assert (book.documents["S:IV6901"].contact, book.documents["P:RR6901"].contact) == (name, name)


def test_express_line_discount_amount_imports_as_its_percentage(tmp_path):
    """IV6902 sells 500 pens at 5 with 500 off (STCRD.DISCAMT, an amount): 20% of the 2,500
    they come to, leaving 2,000. The line carries 20 as its percentage, never 500; writing the
    books back gives Express its 500 again. An amount off a line of no value, or more than the
    line comes to, is refused."""
    from celerp.importers.adapters.express.book import read_express, write_tables

    book = _book(tmp_path)
    assert [(ln.discount, ln.net) for ln in book.documents["S:IV6902"].lines] == [(Decimal("20"), Decimal("2000"))]
    manifest = _adapter().build_manifest([_artifact(tmp_path, build.backup())], FULL)
    [doc] = [d for d in manifest.bundle.documents if d.ref == "IV6902"]
    assert [(ln.discount_percent, ln.total_price) for ln in doc.line_items] == [(Decimal("20"), Decimal("2000"))]
    [card] = [r for r in write_tables(book)["STCRD"] if r["DOCNUM"] == "IV6902"]
    assert (card["DISCAMT"], card["TRNVAL"]) == (Decimal("500"), Decimal("2000"))
    assert read_express(write_tables(book)) == book

    for quantity, price, discount, value in ((0, 0, 10, -10), (1, 10, 20, -10)):
        tables = build.company()
        [pens] = [r for r in tables["STCRD"].records if r["DOCNUM"] == "IV6902"]
        pens.update(TRNQTY=Decimal(quantity), UNITPR=Decimal(price), DISCAMT=Decimal(discount), TRNVAL=Decimal(value))
        assert _refused(_book, tmp_path, build.backup(tables)) == t(
            "migration.err_express_line_discount", number="IV6902", line="1", discount=f"{discount:,}",
            gross=f"{quantity * price:,}"), (quantity, price)


@pytest.mark.parametrize("quantity, price, discount, percent", [
    ("500", "5", "500", "20"),
    ("1", "100", "100", "100"),
    ("3", "1", "1", "33.3333"),
    ("3", "0.07", "0.07", "33.3333"),
    ("12", "2083.35", "0.37", "0.00148"),
    ("1", "30000000", "10000000", "33.33333333"),
    ("1", "999999999.99", "0.01", "1.000000000E-9"),
    ("2.5", "3.33", "0.01", "0.1201"),
], ids=["whole", "all-of-it", "a-third", "a-third-of-satang", "odd-satang-large-line", "a-third-of-millions",
        "a-satang-off-a-billion", "fractional-quantity"])
def test_express_line_discount_amount_is_carried_as_the_percentage_that_gives_it_back(
        quantity, price, discount, percent):
    """Whatever the line comes to, a discount amount Express states is carried as a percentage,
    at the fewest places from four that give the same amount back to the satang, which the
    books store and write back to Express as it was."""
    from celerp.importers.adapters.express.book import discount_amount, discount_percent
    from celerp.services.money import to_stored_float

    card = {"TRNQTY": Decimal(quantity), "UNITPR": Decimal(price), "DISCAMT": Decimal(discount), "SEQNUM": "1"}
    carried = discount_percent("IV6902", card)
    assert carried == Decimal(percent)
    line = SimpleNamespace(quantity=card["TRNQTY"], unit_price=card["UNITPR"], discount=carried)
    assert discount_amount(line) == card["DISCAMT"]
    assert Decimal(repr(to_stored_float(carried))) == carried


@pytest.mark.parametrize("quantity, price, discount", [
    ("1", "0.0565", "0.06"),
    ("2.5", "12.33", "30.83"),
    ("1", "0.0550", "0.06"),
], ids=["shown-rounded-up", "weighed", "shown-rounded-up-from-half"])
def test_express_line_given_away_at_the_amount_express_shows_is_carried(quantity, price, discount):
    """Express keeps quantity and unit price to four places, so a line can be worth a fraction
    of a satang less than the amount it shows. Given away, its discount is that shown amount:
    100 percent gives it back, and the line nets nothing."""
    from celerp.importers.adapters.express.book import _Reader, discount_percent

    card = {"TRNQTY": Decimal(quantity), "UNITPR": Decimal(price), "DISCAMT": Decimal(discount),
            "TRNVAL": Decimal("0.00"), "SEQNUM": "1", "STKCOD": "P1", "STKDES": "Pens"}
    assert discount_percent("IV6902", card) == 100
    assert _Reader.line(None, "IV6902", card, "4000").net == 0


# Four-place quantities and unit prices (STCRD TRNQTY, UNITPR B8.4) whose products are worth
# exactly, more than and less than the satang they show, and lines up to a trillion.
_QUANTITIES = ("1", "2.5", "0.3333", "3.0001", "7.4999", "12.3456")
_PRICES = ("0.0001", "0.0049", "0.005", "0.0549", "0.0550", "0.0565", "1.2345", "12.33", "99.9999")
_LARGE = (("99999.9999", "99999.9999"), ("3", "333333333.3333"), ("1", "999999999.9999"),
          ("0.3333", "2999999999.9999"))
_SATANG = Decimal("0.01")


def test_every_express_line_discount_is_carried_unless_no_percentage_gives_it_back():
    """The whole class over a bounded domain: every discount amount from none to a satang past
    the line's shown value (quantity x unit price to the satang) on small lines, and the edges
    (none, a satang, the shown value less a satang, the shown value, a satang more) on large
    ones. An amount up to the shown value is carried as a percentage from 0 to 100 that gives
    it back, the line netting what Express states for it (TRNVAL, the shown value less the
    discount) and writing the same amount back; an amount above it is refused, since no
    percentage of the line comes to more than the line shows."""
    from celerp.importers.adapters.express.book import _Reader, discount_amount, discount_percent
    from celerp.services.money import round_money, to_stored_float

    lines = [(Decimal(q), Decimal(p)) for q in _QUANTITIES for p in _PRICES]
    lines += [(Decimal(q), Decimal(p)) for q, p in _LARGE]
    rounded = {(q * p > round_money(q * p, "THB")) - (q * p < round_money(q * p, "THB")) for q, p in lines}
    assert rounded == {-1, 0, 1}   # products shown rounded up, exact and rounded down are all in the domain
    wrong, cases = [], 0   # cases counted to report the share wrong
    for quantity, price in lines:
        shown = round_money(quantity * price, "THB")
        steps = int(shown / _SATANG) + 1
        amounts = ([n * _SATANG for n in range(steps + 1)] if shown <= 20 else
                   [Decimal(0), _SATANG, shown - _SATANG, shown, shown + _SATANG])
        for amount in amounts:
            cases += 1
            card = {"TRNQTY": quantity, "UNITPR": price, "DISCAMT": amount, "TRNVAL": shown - amount,
                    "SEQNUM": "1", "STKCOD": "P1", "STKDES": "Pens"}
            case = (str(quantity), str(price), str(amount))
            if amount > shown:
                refusal = t("migration.err_express_line_discount", number="IV6902", line="1",
                            discount=f"{amount.normalize():,f}", gross=f"{(quantity * price).normalize():,f}")
                if _refused(_Reader.line, None, "IV6902", card, "4000") != refusal:
                    wrong.append((case, "not refused as a discount more than the line"))
                continue
            try:
                line = _Reader.line(None, "IV6902", card, "4000")
            except ScanError as refused:
                wrong.append((case, str(refused)))
                continue
            percent = discount_percent("IV6902", card)
            if line.net != shown - amount or line.discount != percent:
                wrong.append((case, f"net {line.net}, discount {line.discount}"))
            elif percent is None:
                if amount:
                    wrong.append((case, "discount dropped"))
            elif not (0 < percent <= 100 and discount_amount(line) == amount
                      and Decimal(repr(to_stored_float(percent))) == percent):
                wrong.append((case, f"percent {percent} gives back {discount_amount(line)}"))
    assert not wrong, (len(wrong), cases, wrong[:10])


def test_express_line_with_no_discount_carries_none():
    from celerp.importers.adapters.express.book import discount_percent

    assert discount_percent("IV6902", {"TRNQTY": Decimal(2), "UNITPR": Decimal(5), "DISCAMT": None,
                                       "SEQNUM": "1"}) is None


def _invoice_row(tables: dict, number: str) -> dict:
    [row] = [r for r in tables["ARTRN"].records if r["DOCNUM"] == number]
    return row


def _figures(number: str, figure: str, stated: str, source: str, computed: str) -> str:
    return t("migration.err_express_document_figures", number=number, figure=figure, stated=stated, source=source,
             computed=computed)


@pytest.mark.parametrize("change, refusal", [
    # The subtotal no longer adds up with the VAT to the total; the ledger and stock cards unchanged.
    (lambda tb: _invoice_row(tb, "IV6902").update(TOTAL=Decimal(1999)),
     lambda: _figures("IV6902", "ARTRN.NETAMT", "2,140", "ARTRN.TOTAL + ARTRN.VATAMT", "2,139")),
    # The VAT register states 139 of VAT on the invoice the document says carries 140.
    (lambda tb: tb["ISVAT"].records[2].update(VAT01=Decimal(139)),
     lambda: _figures("IV6902", "ISVAT.VAT01", "139", "ARTRN.VATAMT", "140")),
    (lambda tb: tb["ISVAT"].records[1].update(AMT01=Decimal(4999)),
     lambda: _figures("RR6901", "ISVAT.AMT01", "4,999", "APTRN.TOTAL", "5,000")),
    # Lines that add up to less than the subtotal.
    (lambda tb: tb["STCRD"].records[1].update(TRNQTY=Decimal(399), TRNVAL=Decimal(1995)),
     lambda: _figures("IV6901", "ARTRN.TOTAL", "10,000", "STCRD.TRNVAL", "9,995")),
    # A line whose value is not its quantity times its price, less its discount.
    (lambda tb: tb["STCRD"].records[0].update(UNITPR=Decimal(79)),
     lambda: t("migration.err_express_line_value", number="IV6901", line="1", stated="8,000", computed="7,900")),
], ids=["total", "register-vat", "register-amount", "lines", "line-value"])
def test_express_document_figures_that_disagree_refused(tmp_path, change, refusal):
    """Express states a document's subtotal, VAT and total on it, its lines on the stock cards
    and its VAT in the VAT register. Where one figure does not follow from the others, the
    backup is refused naming the document and both figures, never read from one of them."""
    tables = build.company()
    change(tables)
    assert _refused(_book, tmp_path, build.backup(tables)) == refusal()


def test_express_vat_register_rows_of_one_document_add_up(tmp_path):
    """A document's VAT may be registered in more than one row: together they state its figures."""
    tables = build.company()
    third = tables["ISVAT"].records[2]
    tables["ISVAT"].records[2:] = [{**third, "AMT01": Decimal(1500), "VAT01": Decimal(105)},
                                   {**third, "AMT01": Decimal(500), "VAT01": Decimal(35)}]
    assert _book(tmp_path, build.backup(tables)) == _book(tmp_path)


def test_express_receivable_or_payable_record_of_another_kind_carrying_money_refused(tmp_path):
    """CN6903 is a receivable record of a kind the importer does not read (RECTYP 9 here, as a
    credit note might be): it credits C002 107 that the ledger also posts, and 107 of it is still
    open. Carrying only its journal would drop what C002 may still apply or have refunded, so the
    backup is refused naming the record; so is a settled payable record of another kind. A record
    of another kind that carries no money is counted in the coverage, as before."""
    from celerp.importers.adapters.express import mapping

    tables = build.company()
    tables["ARTRN"].records.append({"RECTYP": "9", "DOCNUM": "CN6903", "DOCDAT": date(2026, 2, 20), "CUSCOD": "C002",
                                    "YOUREF": "", "DUEDAT": None, "TOTAL": Decimal(100), "VATAMT": Decimal(7),
                                    "NETAMT": Decimal(107), "REMAMT": Decimal(107), "DOCSTAT": " "})
    tables["GLJNL"].records.append(_journal_header("CN6903", date(2026, 2, 20)))
    tables["GLJNLIT"].records += build._lines("CN6903", ("4100", 100, "", ""), ("2120", 7, "", ""),
                                              ("1130", -107, "", ""))
    build.close(tables)
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_record_kind", number="CN6903", table="ARTRN", kind="9")

    tables = build.company()
    tables["APTRN"].records.append({**tables["APTRN"].records[0], "RECTYP": "7", "DOCNUM": "PV6901",
                                    "REMAMT": Decimal(0)})
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_record_kind", number="PV6901", table="APTRN", kind="7")

    tables = build.company()
    tables["APTRN"].records.append({**tables["APTRN"].records[0], "RECTYP": "7", "DOCNUM": "PV6901",
                                    **dict.fromkeys(("TOTAL", "VATAMT", "NETAMT", "REMAMT"), Decimal(0))})
    manifest = _adapter().build_manifest([_artifact(tmp_path, build.backup(tables))], FULL)
    assert {r.source_type: r.count for r in manifest.coverage}.get(mapping.OTHER_RECORD) == 1


@pytest.mark.parametrize("order", [("IV6901", "IV6902"), ("IV6902", "IV6901")], ids=["first", "second"])
def test_express_receipt_settling_two_customers_refused(tmp_path, order):
    """RE6901 receives 10,700 and its lines name IV6901 of one customer and IV6902 of another. One
    receipt journal posts to one party, so whichever line came last would decide whose money it
    was: the backup is refused naming the receipt and both customers, in either row order."""
    names = {k: d.contact for k, d in _book(tmp_path).documents.items()}
    tables = build.company()
    amounts = {"IV6901": Decimal(10000), "IV6902": Decimal(700)}
    tables["ARRCPIT"].records = [{"RCPNUM": "RE6901", "DOCNUM": n, "RECTYP": "3", "RCVAMT": amounts[n]} for n in order]
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_receipt_parties", voucher="RE6901",
        contacts=", ".join(sorted((names["S:IV6901"], names["S:IV6902"]))))


def test_express_backup_missing_a_financial_table_refused(tmp_path):
    """A backup without STLOC holds no word on what stock is where; one without ARTRN or GLBAL none
    on what customers owe or what the ledger stated. Absent is not empty: each is refused naming
    the missing tables, while a present but empty STLOC reads as a company holding no stock."""
    tables = build.company()
    del tables["STLOC"]
    assert _refused(_book, tmp_path, build.backup(tables)) == t("migration.err_express_tables_missing", tables="STLOC")

    tables = build.company()
    del tables["ARTRN"], tables["GLBAL"]
    assert _refused(_book, tmp_path, build.backup(tables)) == t("migration.err_express_tables_missing",
                                                               tables="ARTRN, GLBAL")

    tables = build.company()
    tables["STLOC"].records = []
    book = _book(tmp_path, build.backup(tables))
    assert not book.holdings and not book.locations


def test_express_posted_invoice_without_its_journal_refused(tmp_path):
    """IV6901 is posted and paid (10,700, nothing open), but its journal and its receipt's are gone
    and no receipt line names it. Carried without a journal it would leave the import, its
    coverage and every check made of it, as if Express never held it: the import is refused naming
    it, in full history and at a cutover alike."""
    from celerp.importers.schema import CIFMode

    tables = build.company()
    for name in ("GLJNL", "GLJNLIT"):
        tables[name].records = [r for r in tables[name].records if r["VOUCHER"] not in ("IV6901", "RE6901")]
    tables["ARRCPIT"].records = []
    build.close(tables)
    data = build.backup(tables)
    assert _book(tmp_path, data).documents["S:IV6901"].amount_due == 0
    for decisions in (FULL, MigrationDecisions(mode=CIFMode.CUTOVER, cutover_date=date(2026, 3, 31))):
        assert _refused(_adapter().build_manifest, [_artifact(tmp_path, data)], decisions) == t(
            "migration.err_document_unposted", number="IV6901")


def _twice(table: str, row: dict, first: bool) -> dict:
    """The company with `row` added to `table`, ahead of its other records or after them."""
    tables = build.company()
    records = tables[table].records
    tables[table].records = [row, *records] if first else [*records, row]
    return tables


@pytest.mark.parametrize("first", [True, False], ids=["before", "after"])
@pytest.mark.parametrize("table, change, key", [
    ("STMAS", {"STKCOD": "PEN-BL", "STKDES": "Red pen", "SELLPR1": Decimal(20)}, "STKCOD PEN-BL"),
    ("GLACC", {"ACCNUM": "4100", "ACCNAM": "Service income"}, "ACCNUM 4100"),
    ("ARMAS", {"CUSCOD": "C002", "CUSNAM": "Bangkok Stationery"}, "CUSCOD C002"),
    ("APMAS", {"SUPCOD": "S001", "SUPNAM": "Lampang Paper"}, "SUPCOD S001"),
    ("ISTAB", {"TABTYP": "DP", "TYPCOD": "01", "TYPDES": "Online"}, "TABTYP DP, TYPCOD 01"),
], ids=["item", "account", "customer", "supplier", "department"])
def test_express_code_used_by_two_records_refused(tmp_path, first, table, change, key):
    """Each Express code names one item, account, customer, supplier or department: a second
    record of the code, whichever comes first, would replace the other or leave its rows on the
    wrong one, so the backup is refused naming the table and the code."""
    tables = build.company()
    row = {**tables[table].records[-1], **change}
    assert _refused(_book, tmp_path, build.backup(_twice(table, row, first))) == t(
        "migration.err_express_key_repeated", table=table, key=key)


@pytest.mark.parametrize("first", [True, False], ids=["before", "after"])
def test_express_balance_row_repeated_refused(tmp_path, first):
    """GLBAL keeps one row of balances per account, department and job: a second row for 4100
    and department 01 would add to or stand for the first, so the backup is refused."""
    tables = build.company()
    [row] = [r for r in tables["GLBAL"].records if (r["ACCNUM"], r["DEPCOD"]) == ("4100", "01")]
    records = tables["GLBAL"].records
    tables["GLBAL"].records = [dict(row), *records] if first else [*records, dict(row)]
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_key_repeated", table="GLBAL", key="ACCNUM 4100, DEPCOD 01")


@pytest.mark.parametrize("table, field", [("GLACC", "ACCNUM"), ("STMAS", "STKCOD"), ("ARMAS", "CUSCOD"),
                                          ("APMAS", "SUPCOD"), ("GLBAL", "ACCNUM")])
def test_express_record_without_its_code_refused(tmp_path, table, field):
    """A record whose code is blank names nothing its other rows can refer to: refused, naming
    the table and the field."""
    tables = build.company()
    tables[table].records.append({**tables[table].records[0], field: ""})
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_key_blank", table=table, field=field)


@pytest.mark.parametrize("first", [True, False], ids=["before", "after"])
def test_express_stock_location_row_repeated_refused(tmp_path, first):
    """STLOC keeps one row per item and location. PEN-BL holds 200 at WH2; a second WH2 row of
    30 (value 150) would keep the item's total while moving stock between locations, whichever
    row came last, so the backup is refused naming the item and location."""
    row = {"STKCOD": "PEN-BL", "LOCCOD": "WH2", "LOCBAL": Decimal(30), "LOCVAL": Decimal(150)}
    assert _refused(_book, tmp_path, build.backup(_twice("STLOC", row, first))) == t(
        "migration.err_express_key_repeated", table="STLOC", key="STKCOD PEN-BL, LOCCOD WH2")


@pytest.mark.parametrize("field", ["STKCOD", "LOCCOD"])
def test_express_stock_location_row_without_its_code_refused(tmp_path, field):
    """A stock row with no item or no location says nothing of where its stock is: refused."""
    tables = build.company()
    tables["STLOC"].records.append({**tables["STLOC"].records[-1], field: "", "LOCBAL": Decimal(5)})
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_key_blank", table="STLOC", field=field)


def test_express_item_code_naming_a_held_location_refused(tmp_path):
    """Stock away from the main location is kept as the item's code, a bar and the location
    (PEN-BL|WH2): an item whose own code is that would have its stock taken for the other's, so the
    backup is refused naming both."""
    tables = build.company()
    tables["STMAS"].records.append({"STKCOD": "PEN-BL|WH2", "STKDES": "Pen set", "SELLPR1": Decimal(9), "STATUS": " "})
    assert _refused(_book, tmp_path, build.backup(tables)) == t(
        "migration.err_express_item_code_holding", code="PEN-BL|WH2", item="PEN-BL", location="WH2")


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_express_zip_of_tables_from_two_folders_refused(tmp_path):
    """The chart and company record from one folder with the journals and the rest from another are
    two companies' files in one zip, each named once: refused as not one company folder. The same
    tables under one folder, or at the top of the zip with a note beside them in another folder,
    read as before."""
    tables = {n: d for n, d in build.members().items() if n.endswith(".DBF")}
    mixed = _zip({("company-a/" if n in ("GLACC.DBF", "ISINFO.DBF") else "company-b/") + n: d for n, d in tables.items()})
    assert _refused(_tables, tmp_path, mixed, "Mixed.zip") == t("migration.err_express_not_folder")
    assert not _adapter().detect([_artifact(tmp_path, mixed, "Mixed.zip")]).matched

    for entries in ({"company-a/" + n: d for n, d in tables.items()}, {**tables, "notes/readme.txt": b"backup of March"}):
        assert _book(tmp_path, _zip(entries), "One.zip") == _book(tmp_path)


def test_express_run_started_before_line_discounts_were_carried_as_percentages_does_not_resume(tmp_path, monkeypatch):
    """IV6902's line discount is now carried as the percentage that gives back its amount, so the
    pinned fixture's import differs from what an earlier importer wrote. A run that importer started
    has cursors over a different step list: resuming it under this importer is refused, while a run
    this importer started resumes."""
    import json

    from celerp.services.migrations import MIGRATION_CIF_VERSION, IncompatibleImporterVersion, _require_same_importer
    from test_adapter_output_pins import CASES, PINS, output_hash
    adapter = _adapter()
    artifacts, decisions = CASES["express"](tmp_path, monkeypatch)
    built = output_hash(adapter, artifacts, decisions)
    earlier = [v for v, pinned in json.loads(PINS.read_text())["express"].items() if pinned != built]
    assert earlier
    for version in earlier:
        with pytest.raises(IncompatibleImporterVersion):
            _require_same_importer(SimpleNamespace(adapter_version=version, cif_version=MIGRATION_CIF_VERSION), adapter)
    _require_same_importer(SimpleNamespace(adapter_version=adapter.adapter_version, cif_version=MIGRATION_CIF_VERSION),
                           adapter)
