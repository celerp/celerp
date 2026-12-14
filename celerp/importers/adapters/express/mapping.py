# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The one mapping between Express tables and the books, data only: the fields each mapped table
is read from and written with, the codes those fields hold, and how every other table is carried.
book.py reads and writes through it; the export module reads the field specs from here."""

from __future__ import annotations

from celerp.importers.adapters.express.dbf import Field
from celerp.importers.schema import CoverageClass


def _fields(specs: str) -> list[Field]:
    """Fields from "NAME:TW[.D]" specs: type T, width W, decimals D."""
    out = []
    for spec in specs.split():
        name, kind = spec.split(":")
        width, _, decimals = kind[1:].partition(".")
        out.append(Field(name, kind[0], int(width), int(decimals or 0)))
    return out


PERIODS = range(1, 13)
FIELDS: dict[str, list[Field]] = {
    "ISINFO": _fields("THINAM:C60 ENGNAM:C60 TAXID:C15 VATRAT:N5.2"),
    "ISPRD": _fields(" ".join(f"BEG{n}:D8 END{n}:D8" for n in PERIODS)),
    "GLACC": _fields("ACCNUM:C15 ACCNAM:C50 LEVEL:N1 PARENT:C15 GROUP:C1 ACCTYP:C1 NATURE:C1 STATUS:C1"),
    "GLJNL": _fields("JNLTYP:C2 VOUDAT:D8 VOUCHER:C12 DESCRP:C50 DOCSTAT:C1"),
    "GLJNLIT": _fields("VOUCHER:C12 ACCNUM:C15 DEPCOD:C4 JOBCOD:C6 DESCRP:C50 TRNTYP:C1 AMOUNT:N13.2"),
    "GLBAL": _fields("ACCNUM:C15 DEPCOD:C4 JOBCOD:C6 BEGLY:B8.2 "
                     + " ".join(f"DEBIT{n}LY:B8.2 CREDIT{n}LY:B8.2" for n in PERIODS)
                     + " DEBITCLS:B8.2 CREDITCLS:B8.2 "
                     + " ".join(f"DEBIT{n}:B8.2 CREDIT{n}:B8.2" for n in PERIODS)),
    "ARMAS": _fields("CUSCOD:C10 PRENAM:C15 CUSNAM:C60 ADDR01:C50 ADDR02:C50 ADDR03:C30 TELNUM:C50 TAXID:C15 "
                     "ORGNUM:N5 STATUS:C1"),
    "APMAS": _fields("SUPCOD:C10 PRENAM:C15 SUPNAM:C60 ADDR01:C50 ADDR02:C50 ADDR03:C20 TELNUM:C50 TAXID:C15 "
                     "ORGNUM:N5 STATUS:C1"),
    "ARTRN": _fields("RECTYP:C1 DOCNUM:C12 DOCDAT:D8 CUSCOD:C10 YOUREF:C30 DUEDAT:D8 TOTAL:B8.2 VATAMT:B8.2 "
                     "NETAMT:B8.2 REMAMT:B8.2 DOCSTAT:C1"),
    "APTRN": _fields("RECTYP:C1 DOCNUM:C12 DOCDAT:D8 SUPCOD:C10 YOUREF:C30 DUEDAT:D8 TOTAL:B8.2 VATAMT:B8.2 "
                     "NETAMT:B8.2 REMAMT:B8.2 DOCSTAT:C1"),
    "ARRCPIT": _fields("RCPNUM:C12 DOCNUM:C12 RECTYP:C1 RCVAMT:B8.2"),
    "APRCPIT": _fields("RCPNUM:C12 DOCNUM:C12 RECTYP:C1 PAYAMT:B8.2"),
    "STCRD": _fields("STKCOD:C20 LOCCOD:C4 DOCNUM:C12 SEQNUM:C3 TRNQTY:B8.4 UNITPR:B8.4 DISCAMT:B8.2 TRNVAL:B8.2 "
                     "STKDES:C50"),
    "STMAS": _fields("STKCOD:C20 STKDES:C50 SELLPR1:B8.4 STATUS:C1"),
    "STLOC": _fields("STKCOD:C20 LOCCOD:C4 LOCBAL:B8.4 LOCVAL:B8.2"),
    "ISVAT": _fields("VATTYP:C1 DOCDAT:D8 DOCNUM:C12 AMT01:B8.2 VAT01:B8.2 DOCSTAT:C1"),
    "BKMAS": _fields("BNKACC:C2 BNKNAM:C50 ACCNUM:C15"),
    "ISTAB": _fields("TABTYP:C2 TYPCOD:C4 SHORTNAM:C15 TYPDES:C50"),
}
TABLES = tuple(FIELDS)

# GLACC.GROUP -> account type; GLACC.STATUS of an account no longer in use.
ACCOUNT_TYPES = {"1": "asset", "2": "liability", "3": "equity", "4": "revenue", "5": "expense"}
INACTIVE = "I"
DEBIT, CREDIT = "D", "C"                        # GLJNLIT.TRNTYP
# (table, RECTYP) -> (document type, the record's name in Express)
DOC_TYPES = {("ARTRN", "3"): ("invoice", "Sales invoice"), ("APTRN", "3"): ("bill", "Purchase bill")}
# Receipt or payment lines: table -> (document key letter, amount field, journal kind). RCPNUM is the
# voucher of the journal that posts the receipt or payment, as DOCNUM is of a document's.
SETTLEMENTS = {"ARRCPIT": ("S", "RCVAMT", "receivable payment"), "APRCPIT": ("P", "PAYAMT", "payable payment")}
DEPARTMENTS = "DP"                              # ISTAB.TABTYP of a department
DEPARTMENT, JOB = "Department", "Job"           # tracking category names

# Coverage labels of records counted but not carried, beside the unmapped table names.
OTHER_FILE = "Report form or index file"
UNMATCHED_VAT = "VAT register entry matching no document"
UNKNOWN_ITEM_STOCK = "Stock of an item not in the stock list"
# The tables every Express company folder keeps, each the only word on its part of the books: one
# that is absent says nothing, which is not the same as one that is present and empty. ISTAB only
# names departments.
REQUIRED = tuple(name for name in FIELDS if name != "ISTAB")
OTHER_RECORD = "Receivable or payable record of another kind"
UNMATCHED_SETTLEMENT = "Receipt or payment line matching no invoice or bill"
# Express states no account per stock card line: when a document's journal books its sale or
# purchase on more than one account, its lines take the one booked the most.
LINE_ACCOUNT_UNSTATED = "Invoice or bill whose lines Express gives no account"
LINE_ACCOUNT_NOTE = "migration.express_line_account_note"

# Records whose money Express also posts to the general ledger journals, which are carried:
# the detail itself is not.
DETAIL = ("APBAL", "APBIL", "APBILIT", "APRCPCQ", "ARBAL", "ARBIL", "ARBILIT", "ARRCPCQ", "BKTRN", "BKTRNIT",
          "FADPRIT", "FAMAS", "PSTRN", "PSTRNIT", "STTRN", OTHER_RECORD)
DETAIL_NOTE = "migration.express_detail_note"
NONFINANCIAL = ("ARTRNRM", "ARSHIP", "GLBUD", "ISSN", "ISSNIT", "JBLIST", "JBMAS", "OESLM", "OESO", "OESOIT", "POPR",
                "POPRIT", "STBOM", "STCOD", "STLOT", "STMIN", "STPRI", "STSTA", "STTAK")
SETTINGS = ("GLFLD", "GLINV", "GLPTT", "GLPTTIT", "GLREP", "GLREPIT", "GLREPTMP", "GLTPL", "GLTPLIT", "ISACC",
            "ISFIXCOD", "ISPRN", "ISREP", "ISRUN", "ISTABM", "ISTAX", "PSBAR", "PSKEY", "PSREP", "PSWS", OTHER_FILE)
COVERAGE: dict[str, CoverageClass] = {
    **{label: CoverageClass.UNSUPPORTED_NONFINANCIAL for label in DETAIL + NONFINANCIAL},
    **{label: CoverageClass.IGNORED_NON_BUSINESS for label in SETTINGS},
    UNMATCHED_VAT: CoverageClass.MAPPED_WITH_LOSS,
    UNKNOWN_ITEM_STOCK: CoverageClass.MAPPED_WITH_LOSS,
    UNMATCHED_SETTLEMENT: CoverageClass.MAPPED_WITH_LOSS,
    LINE_ACCOUNT_UNSTATED: CoverageClass.MAPPED_WITH_LOSS,
}
