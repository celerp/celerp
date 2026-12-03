"""Every reader that decodes an upload charges one memory budget, tabular.Holding (directly, or
through Unpacking or BoundedZip, which charge kept files to it), and only Holding compares what a
read holds with MAX_HELD. A new reader that decodes outside it fails here until it is put on it or
named in EXEMPT with why it holds nothing the budget must count."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IMPORTERS = ROOT / "celerp" / "importers"
DECODES = re.compile(r"json\.loads?\(|csv\.(reader|DictReader)\(|load_workbook\(|btrieve\.records\(|dbf\.read\(|"
                     r"\bdecode\(|zlib\.decompress|decompressobj\(|ET\.(parse|fromstring)|iterparse\(|"
                     r"openqbw\.open_book\(|reader\.rows\(|pickle\.loads")
CHARGES = re.compile(r"\bHolding\b|\bholding\.|\bUnpacking\b|\bBoundedZip\b")
COMPARES = re.compile(r"[<>]=?\s*MAX_HELD\b|\bMAX_HELD\s*[<>]")
EXEMPT = {
    "importer.py": "the command line's own manifest file, on the operator's machine, not an upload",
    "adapters/attachment_files.py": "checks that an attachment already read, within its size limit, is text",
    "adapters/express/lzw.py": "unpacks one member to the size its container admitted to Unpacking before it",
    "adapters/manager_io/protobuf.py": "decodes one object within DecodeLimits; manager_io/book.py charges what it decodes",
    "adapters/manager_io/sqlite_reader.py": "decodes the one object that names the file's schema version",
    "adapters/qbd/qbb.py": "inflates to disk a piece at a time; holds the backup and one piece "
                           "(test_qbb_unpack_holds_the_backup_and_one_piece)",
}


def _modules():
    return {p.relative_to(IMPORTERS).as_posix(): p.read_text(encoding="utf-8") for p in IMPORTERS.rglob("*.py")}


def test_every_reader_that_decodes_an_upload_charges_the_shared_budget():
    modules = _modules()
    decoding = {name for name, text in modules.items() if DECODES.search(text)}
    outside = sorted(n for n in decoding - EXEMPT.keys() if not CHARGES.search(modules[n]))
    assert outside == [], f"decodes an upload outside tabular.Holding: {outside}"
    assert sorted(EXEMPT.keys() - decoding) == [], "an exemption for a module that no longer decodes"


def test_only_the_shared_budget_compares_what_a_read_holds_with_the_limit():
    found = {name: len(COMPARES.findall(text)) for name, text in _modules().items() if COMPARES.search(text)}
    assert found == {"tabular.py": 2}, found
