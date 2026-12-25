"""No upload makes an importer hold or unpack more than its admission bound, whatever its archive
declares: every file read from an archive goes through tabular.BoundedZip, which refuses a file
that unpacks past MAX_RATIO times its packed size (above RATIO_FLOOR), or that takes the running
total past MAX_HELD (held in memory) or MAX_UNPACKED (streamed), before a byte of it is unpacked.
One hostile shape per archive adapter and the boundary itself; test_zip_opens guards that no
importer reads an archive any other way."""
from __future__ import annotations

import io
import json
import os
import warnings
import zipfile

import pytest

from celerp.importers import tabular
from celerp.importers.adapters.base import ScanError, SourceRevisionError
from fixtures.manager_io.support import artifact
from migration_support import migration_env, scan_upload  # noqa: F401 - fixtures
from ui.i18n import refusal_text, t

PAD = bytes(4 * 1024 ** 2)  # packs about a thousand to one, past MAX_RATIO and above RATIO_FLOOR


def _zip(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in files.items():
            z.writestr(name, data)
    return out.getvalue()


def _infos(data: bytes) -> list[zipfile.ZipInfo]:
    return zipfile.ZipFile(io.BytesIO(data)).infolist()


@pytest.fixture
def opened(monkeypatch) -> list[str]:
    """The name of every file any zip opens from here on."""
    names: list[str] = []
    real_open = zipfile.ZipFile.open

    def recording(self, member, mode="r", *args, **kwargs):
        if mode == "r":
            names.append(member if isinstance(member, str) else member.filename)
        return real_open(self, member, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", recording)
    return names


def _upload(tmp_path, data: bytes, name: str):
    path = tmp_path / name
    path.write_bytes(data)
    return artifact(path)


class HeldTooMuch(Exception):
    """The refusal of the read's Holding in the boundary tests."""


def _bounded(archive: zipfile.ZipFile) -> tabular.BoundedZip:
    """`archive` read as one read: what it keeps is charged to a Holding of its own."""
    return tabular.BoundedZip(archive, tabular.Holding(0, HeldTooMuch()))


# ── The boundary ──────────────────────────────────────────────────────────────

def test_a_file_past_the_ratio_is_refused_unopened(opened):
    archive = zipfile.ZipFile(io.BytesIO(_zip({"a.bin": b"x", "bomb.bin": PAD})))
    reader = _bounded(archive)
    with pytest.raises(tabular.MemberTooLarge) as refused:
        reader.read_all(archive.infolist())
    assert refused.value.name == "bomb.bin" and opened == []
    with pytest.raises(tabular.MemberTooLarge):
        _bounded(archive).open("bomb.bin")
    assert opened == []


def test_a_small_file_is_not_held_to_the_ratio():
    """A mostly empty file at or under RATIO_FLOOR is read however well it packs."""
    small = bytes(tabular.RATIO_FLOOR)
    archive = zipfile.ZipFile(io.BytesIO(_zip({"sparse.dat": small})))
    info = archive.getinfo("sparse.dat")
    assert info.file_size > tabular.MAX_RATIO * info.compress_size
    assert _bounded(archive).read("sparse.dat") == small


def test_the_running_held_total_is_refused_before_the_file_that_crosses_it(monkeypatch, opened):
    files = {"a": b"1" * 100, "b": b"2" * 100, "c": b"3" * 100}
    archive = zipfile.ZipFile(io.BytesIO(_zip(files)))
    monkeypatch.setattr(tabular, "MAX_HELD", 250)
    reader = _bounded(archive)
    assert reader.read("a") == files["a"] and reader.read("b") == files["b"]
    with pytest.raises(HeldTooMuch):
        reader.read("c")
    assert opened == ["a", "b"]


def test_the_running_streamed_total_is_refused_and_a_file_is_charged_once(monkeypatch, opened):
    files = {"a": b"1" * 100, "b": b"2" * 100}
    archive = zipfile.ZipFile(io.BytesIO(_zip(files)))
    monkeypatch.setattr(tabular, "MAX_UNPACKED", 150)
    reader = _bounded(archive)
    for _ in range(3):  # opened again, as a reader that checks a file's head and then reads it does
        with reader.open("a") as f:
            assert f.read() == files["a"]
    with pytest.raises(tabular.MemberTooLarge):
        reader.open("b")
    assert opened == ["a", "a", "a"]


def test_a_file_kept_twice_is_charged_twice(monkeypatch):
    archive = zipfile.ZipFile(io.BytesIO(_zip({"a": b"1" * 100})))
    monkeypatch.setattr(tabular, "MAX_HELD", 150)
    reader = _bounded(archive)
    reader.read_all(["a"])
    with pytest.raises(HeldTooMuch):
        reader.read(zipfile.ZipInfo("a"))
    assert reader.unpacking.holding.held == 200


def test_a_name_the_zip_does_not_hold_is_a_key_error_and_charges_nothing(opened):
    """As zipfile answers, a name the archive does not hold is a KeyError for each way of
    reading, and nothing is charged or opened."""
    reader = _bounded(zipfile.ZipFile(io.BytesIO(_zip({"a": b"1"}))))
    for read in (reader.read, reader.open, lambda member: reader.read_all([member])):
        with pytest.raises(KeyError):
            read("missing.csv")
    assert (reader.unpacking.holding.held, reader.unpacking.streamed, reader.streamed, opened) == (0, 0, set(), [])


def test_held_and_streamed_are_counted_apart(monkeypatch):
    archive = zipfile.ZipFile(io.BytesIO(_zip({"a": b"1" * 100, "b": b"2" * 100})))
    monkeypatch.setattr(tabular, "MAX_HELD", 150)
    monkeypatch.setattr(tabular, "MAX_UNPACKED", 150)
    reader = _bounded(archive)
    reader.read("a")
    with reader.open("b") as f:
        f.read()
    assert (reader.unpacking.holding.held, reader.unpacking.streamed) == (100, 100)


# ── Sage 50 .ptb ──────────────────────────────────────────────────────────────

def _padded_ptb() -> bytes:
    """A small .ptb whose every table file unpacks to megabytes of padding."""
    from fixtures.sage50_ptb import build

    tables = build.company()
    return build.ptb(tables, members={t.location: build.dat(t) + PAD for t in tables.values()})


def _read_ptb(tmp_path, data: bytes):
    from celerp.importers.adapters.sage50.book import read_ptb

    return read_ptb(_upload(tmp_path, data, "Books.ptb"), "ETB")


def test_ptb_whose_tables_unpack_past_the_ratio_is_refused_with_no_table_held(tmp_path, opened):
    data = _padded_ptb()
    assert len(data) < 1024 ** 2
    with pytest.raises(ScanError) as refused:
        _read_ptb(tmp_path, data)
    assert str(refused.value) == t("migration.err_file_too_large")
    assert not [n for n in opened if n.upper().endswith(".DAT")]


def test_ptb_whose_tables_together_pass_the_held_limit_is_refused_with_no_table_held(tmp_path, monkeypatch, opened):
    from fixtures.sage50_ptb import build

    data = build.ptb()
    held = sum(i.file_size for i in _infos(data) if i.filename.upper() != "INDEX.DDF")
    monkeypatch.setattr(tabular, "MAX_HELD", held - 1)
    with pytest.raises(ScanError) as refused:
        _read_ptb(tmp_path, data)
    assert str(refused.value) == t("migration.err_file_too_large")
    assert not [n for n in opened if n.upper().endswith(".DAT")]
    # The read also charges what it builds from the files (tabular.Holding), so it is admitted at
    # the most it holds, measured on one read, and refused one byte below it.
    monkeypatch.setattr(tabular, "MAX_HELD", 1 << 62)
    peaks, hold = [], tabular.Holding.hold
    monkeypatch.setattr(tabular.Holding, "hold", lambda self, size: (hold(self, size), peaks.append(self.held)))
    assert _read_ptb(tmp_path, data).company_name
    monkeypatch.setattr(tabular.Holding, "hold", hold)
    assert max(peaks) >= held
    monkeypatch.setattr(tabular, "MAX_HELD", max(peaks))
    assert _read_ptb(tmp_path, data).company_name
    monkeypatch.setattr(tabular, "MAX_HELD", max(peaks) - 1)
    with pytest.raises(ScanError):
        _read_ptb(tmp_path, data)


@pytest.mark.asyncio
async def test_ptb_scan_past_the_bound_is_refused_and_leaves_nothing_behind(client, migration_env, monkeypatch,
                                                                           tmp_path):
    from celerp.importers.adapters import registry
    from celerp.importers.adapters.sage50.adapter import Sage50Adapter

    monkeypatch.setattr(registry, "_ADAPTERS", (*registry._ADAPTERS, Sage50Adapter()))
    r = await scan_upload(client, _padded_ptb(), name="Books.ptb", source="sage50")
    assert r.status_code == 422, r.text
    assert refusal_text(r.json()["detail"]) == t("migration.err_file_too_large")
    scans = tmp_path / "migration_scans"
    assert not scans.exists() or not any(scans.iterdir())


# ── Express zipped company folder ────────────────────────────────────────────

def test_express_folder_whose_table_unpacks_past_the_ratio_is_refused_unopened(tmp_path, opened):
    from celerp.importers.adapters.express.adapter import ExpressAdapter
    from fixtures.express import build

    name = build.FOLDER + "STCRD.DBF"
    data = build.folder_zip(files={"STCRD.DBF": PAD})
    with pytest.raises(ScanError) as refused:
        ExpressAdapter().read_tables(_upload(tmp_path, data, "SIAMPAPER.zip"))
    assert str(refused.value) == t("migration.err_express_member_too_large", name=name)
    assert not [n for n in opened if n.upper().endswith(".DBF")]


# ── QuickBooks Online export zip ─────────────────────────────────────────────

def test_export_zip_whose_file_unpacks_past_the_ratio_is_refused_unopened(tmp_path, opened):
    from celerp.importers.adapters.exports import QuickBooksOnlineAdapter
    from fixtures.qbo_export import build as qbo

    data = _zip({**qbo.files(), "Padding.csv": PAD})
    with pytest.raises(ScanError) as refused:
        QuickBooksOnlineAdapter().inspect([_upload(tmp_path, data, "export.zip")])
    assert t("migration.err_export_archive_too_large", name="export.zip") in str(refused.value)
    assert opened == []


def test_export_zip_whose_files_together_pass_the_held_limit_is_refused_unopened(tmp_path, monkeypatch, opened):
    from celerp.importers.adapters.exports import QuickBooksOnlineAdapter
    from fixtures.qbo_export import build as qbo

    data = _zip(qbo.files())
    monkeypatch.setattr(tabular, "MAX_HELD", sum(i.file_size for i in _infos(data)) - 1)
    with pytest.raises(ScanError) as refused:
        QuickBooksOnlineAdapter().inspect([_upload(tmp_path, data, "export.zip")])
    assert t("migration.err_file_too_large") in str(refused.value)
    assert opened == []


# ── Odoo backup zip ──────────────────────────────────────────────────────────

def _odoo(extra: dict[str, bytes] | None = None) -> bytes:
    from fixtures.odoo_backup import build

    return _zip({"manifest.json": json.dumps(build.manifest(17)).encode(),
                 "dump.sql": build.dump_sql(build.tables(17)).encode(), **(extra or {})})


def test_odoo_stored_file_past_the_ratio_is_refused_unopened(tmp_path, opened):
    from celerp.importers.adapters.odoo import dump

    backup = dump.Backup(_upload(tmp_path, _odoo({"filestore/ab/abcdef": PAD}), "harbour.zip").path)
    with pytest.raises(SourceRevisionError) as refused:
        backup.stored_file("ab/abcdef", 25 * 1024 ** 2)
    assert str(refused.value) == t("migration.err_file_too_large")
    assert "filestore/ab/abcdef" not in opened


def test_odoo_backup_streaming_past_the_unpacked_limit_is_refused(tmp_path, monkeypatch, opened):
    from celerp.importers.adapters.odoo import dump

    data = _odoo()
    sizes = {i.filename: i.file_size for i in _infos(data)}
    monkeypatch.setattr(tabular, "MAX_UNPACKED", sizes["manifest.json"] + sizes["dump.sql"] - 1)
    with pytest.raises(SourceRevisionError) as refused:
        dump.Backup(_upload(tmp_path, data, "harbour.zip").path)
    assert str(refused.value) == t("migration.err_file_too_large")
    assert "dump.sql" not in opened


# ── Every normal-size fixture still reads ────────────────────────────────────

def test_every_archive_fixture_reads_within_the_bound(tmp_path):
    from celerp.importers.adapters.exports import QuickBooksOnlineAdapter
    from celerp.importers.adapters.express.adapter import ExpressAdapter
    from celerp.importers.adapters.odoo import dump
    from fixtures.express import build as express
    from fixtures.qbo_export import build as qbo
    from fixtures.sage50_ptb import build as sage

    assert _read_ptb(tmp_path, sage.ptb()).company_name == sage.COMPANY_NAME
    assert ExpressAdapter().read_tables(_upload(tmp_path, express.folder_zip(), "SIAMPAPER.zip"))
    assert QuickBooksOnlineAdapter().inspect([_upload(tmp_path, qbo.export_zip(), "export.zip")]).company_name
    assert dump.Backup(_upload(tmp_path, _odoo(), "harbour.zip").path).version == 17


# ── Every archive adapter, whatever names, sizes or order its zip claims ────

def test_export_zip_that_repeats_a_file_name_is_refused_with_nothing_held(tmp_path, monkeypatch, opened):
    """A tiny Sales.csv, then two more of that name that unpack large: refused before any is read,
    not the first charged and the others read free."""
    from celerp.importers.adapters.exports import files

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z, pytest.warns(UserWarning):
        z.writestr("Sales.csv", "Date,Amount\n")
        for _ in range(2):
            z.writestr("Sales.csv", bytes(600 * 1024))
    monkeypatch.setattr(tabular, "MAX_HELD", 1024 ** 2)
    tables, strangers = files.read_set([_upload(tmp_path, out.getvalue(), "export.zip")], ())
    assert tables == [] and strangers == [files.Stranger("export.zip", t("migration.err_export_unreadable", name="export.zip"))]
    assert opened == []


def _understated(data: bytes) -> bytes:
    """`data` with every size its central directory lists cut to one byte."""
    out = bytearray(data)
    at = out.find(b"PK\x01\x02")
    while at != -1:
        out[at + 24:at + 28] = (1).to_bytes(4, "little")
        at = out.find(b"PK\x01\x02", at + 4)
    return bytes(out)


def _respelled(data: bytes, spell) -> bytes:
    """`data` with a second entry beside each file, at the name `spell` gives it."""
    source = zipfile.ZipFile(io.BytesIO(data))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        for info in source.infolist():
            body = source.read(info)
            z.writestr(info.filename, body)
            if not info.is_dir():
                z.writestr(spell(info.filename), body * 2)
    return out.getvalue()


def _readers():
    """Each archive adapter's real fixture and how it reads one upload (refusals it may raise)."""
    from celerp.importers.adapters.exports import files
    from celerp.importers.adapters.express.adapter import ExpressAdapter
    from celerp.importers.adapters.odoo import dump
    from fixtures.express import build as express
    from fixtures.qbo_export import build as qbo
    from fixtures.sage50_ptb import build as sage
    from celerp.importers.adapters.exports.qbo import LAYOUTS

    def exports(path):
        tables, strangers = files.read_set([artifact(path)], LAYOUTS)
        if strangers and not tables:
            raise ScanError(strangers[0].reason)

    return {
        "exports": (qbo.export_zip(), "export.zip", exports),
        "express": (express.folder_zip(), "SIAMPAPER.zip", lambda p: ExpressAdapter().read_tables(artifact(p))),
        "sage50": (sage.ptb(), "Books.ptb", lambda p: _read_ptb(p.parent, p.read_bytes())),
        "odoo": (_odoo(), "harbour.zip", lambda p: dump.Backup(p).version),
    }


SHAPES = {
    "duplicate": (lambda d: _respelled(d, lambda n: n), True),
    "case": (lambda d: _respelled(d, str.swapcase), True),
    "parent": (lambda d: _respelled(d, lambda n: "a/../" + n), True),
    "dot": (lambda d: _respelled(d, lambda n: "./" + n), True),
    "understated": (_understated, False),
}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("adapter", ["exports", "express", "sage50", "odoo"])
def test_every_archive_adapter_charges_what_it_reads_whatever_the_zip_claims(tmp_path, monkeypatch, adapter, shape):
    """A hostile shape of each adapter's real archive is refused, or every byte unpacked from it
    was charged first: a file listed twice, at a case or folder variant of its path, or listed
    smaller than it is."""
    data, name, read = _readers()[adapter]
    make, refused = SHAPES[shape]
    path = tmp_path / name
    path.write_bytes(make(data))
    charged = {"n": 0}
    unpacked = {"n": 0}
    admit = tabular.Unpacking.admit
    crc = zipfile.ZipExtFile._update_crc

    def charging(self, member, size, packed, *, held=True):
        admit(self, member, size, packed, held=held)
        charged["n"] += size

    def counting(self, newdata):
        unpacked["n"] += len(newdata)
        return crc(self, newdata)

    monkeypatch.setattr(tabular.Unpacking, "admit", charging)
    monkeypatch.setattr(zipfile.ZipExtFile, "_update_crc", counting)
    try:
        read(path)
        outcome = "read"
    except (ScanError, SourceRevisionError):
        outcome = "refused"
    assert unpacked["n"] <= charged["n"]
    if refused:
        assert (outcome, unpacked["n"]) == ("refused", 0)


def _one_read_readers(tmp_path):
    """Each reader that holds an upload, with the files of one upload: the archive adapters, an
    export set of separate files and an Express backup."""
    from celerp.importers.adapters.exports import files
    from celerp.importers.adapters.exports.qbo import LAYOUTS
    from celerp.importers.adapters.express.adapter import ExpressAdapter
    from fixtures.express import build as express
    from fixtures.qbo_export import build as qbo

    from celerp.importers.adapters.odoo import adapter as odoo_adapter
    from celerp.importers.adapters.odoo.book import read_odoo
    from celerp.importers.adapters.odoo.dump import Backup

    def odoo(path):
        with Backup(path) as backup:
            return read_odoo(backup, None)

    def export_set(*paths):
        """The set read; a file of it refused as too large refuses the read."""
        too_large = t("migration.err_file_too_large")
        if any(s.reason == too_large for s in files.read_set([artifact(p) for p in paths], LAYOUTS)[1]):
            raise ScanError(too_large)

    readers = {name: ([(file, data)], read) for name, (data, file, read) in _readers().items()}
    readers["exports"] = (readers["exports"][0], export_set)
    readers["odoo"] = (readers["odoo"][0], odoo)

    def odoo_run(path):
        """A run's first step on a backup: its book read and its files screened."""
        odoo_adapter._books.cache_clear()
        odoo_adapter.OdooAdapter().inspect([artifact(path)])

    def odoo_later_step(path):
        """A later step of the run, on the book kept from the first."""
        odoo_adapter.OdooAdapter().inspect([artifact(path)])

    readers["odoo run"] = (readers["odoo"][0], odoo_run)
    readers["odoo later step"] = (readers["odoo"][0], odoo_later_step)
    readers["export files"] = (list(qbo.files().items()), export_set)
    readers["express backup"] = ([("SIAMPAPER.bak", express.backup())],
                                 lambda p: ExpressAdapter().read_tables(artifact(p)))
    return readers


READERS = ["exports", "express", "sage50", "odoo", "export files", "express backup", "odoo run", "odoo later step"]


def _held_by_repeated_reads(folder: str) -> dict[str, list[int]]:
    """What each reader's Holding held on three reads of the same files, in this process."""
    import pathlib

    holdings: list[tabular.Holding] = []
    init = tabular.Holding.__init__

    def recording(self, held, refusal):
        init(self, held, refusal)
        holdings.append(self)

    tabular.Holding.__init__ = recording
    held = {}
    for reader in READERS:
        tmp_path = pathlib.Path(folder) / reader
        tmp_path.mkdir()
        uploads, read = _one_read_readers(tmp_path)[reader]
        paths = []
        for name, data in uploads:
            paths.append(tmp_path / name)
            paths[-1].write_bytes(data)
        holdings.clear()
        for _ in range(3):
            read(*paths)
        held[reader] = [h.held for h in holdings]
    return held


@pytest.fixture(scope="module")
def repeated_reads(tmp_path_factory) -> dict[str, list[int]]:
    """_held_by_repeated_reads in a fresh interpreter, where no earlier test has warmed what a
    reader builds (an instance's attribute table is sized by the instances made before it)."""
    import subprocess
    import sys
    from pathlib import Path

    tests = Path(__file__).parent
    code = ("import json, sys; import test_import_archive_bound as m; "
            "print(json.dumps(m._held_by_repeated_reads(sys.argv[1])))")
    done = subprocess.run([sys.executable, "-c", code, str(tmp_path_factory.mktemp("repeated"))],
                          cwd=tests.parent, env={**os.environ, "PYTHONPATH": f"{tests}{os.pathsep}{tests.parent}"},
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout.splitlines()[-1])


@pytest.mark.timeout(150)  # the repeated_reads fixture waits up to 120 s on its subprocess
@pytest.mark.parametrize("reader", READERS)
def test_a_read_charges_the_same_however_often_it_is_made(repeated_reads, reader):
    """The bound is a fact of the upload: every read of the same files charges its Holding the
    same total, whatever ran before it in the process, so an upload admitted once is admitted
    again and one refused once is refused again."""
    held = repeated_reads[reader]
    assert len(held) == 3 and len(set(held)) == 1, held


@pytest.mark.parametrize("reader", READERS)
def test_one_read_charges_everything_it_holds_to_one_holding(tmp_path, monkeypatch, reader):
    """Everything one read of an upload holds (the file's bytes, every file it unpacks and every
    row it decodes, across all the files of the upload) is charged to the read's one Holding, so
    the read is refused once the total passes MAX_HELD, never only once one part of it does."""
    uploads, read = _one_read_readers(tmp_path)[reader]
    paths = []
    for name, data in uploads:
        paths.append(tmp_path / name)
        paths[-1].write_bytes(data)
    holdings: list[tabular.Holding] = []
    init = tabular.Holding.__init__

    def recording(self, held, refusal):
        init(self, held, refusal)
        holdings.append(self)

    monkeypatch.setattr(tabular.Holding, "__init__", recording)
    read(*paths)
    assert len(holdings) == 1
    total = holdings[0].held
    monkeypatch.setattr(tabular, "MAX_HELD", total)
    read(*paths)
    monkeypatch.setattr(tabular, "MAX_HELD", total - 1)
    with pytest.raises((ScanError, SourceRevisionError)):
        read(*paths)
