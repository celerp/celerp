# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1

"""Each company's document counters moved to per-period counters on a migration connection,
and back on a downgrade. The conversion itself lives with the numbering
(celerp_docs.sequences.convert_stored_counters, restore_stored_counters); this reads and writes
the settings as text, so a SQL_ASCII database converts the same as a UTF8 one.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import sqlalchemy as sa

from celerp.json_text import dump_existing_json
from celerp.migrations._json_compat import decode_json_value
from celerp.services.business_time import business_today


def _companies(conn) -> list:
    return [row[0] for row in conn.execute(sa.text("SELECT id FROM companies ORDER BY id")).all()]


def _company(conn, company_id, lock: bool = False) -> SimpleNamespace:
    return SimpleNamespace(settings=decode_json_value(conn.execute(sa.text(
        "SELECT CAST(settings AS text) FROM companies WHERE id = CAST(:c AS uuid)" + (" FOR UPDATE" if lock else "")),
        {"c": str(company_id)}).scalar()) or {})


def _save(conn, company_id, company: SimpleNamespace) -> None:
    conn.execute(sa.text("UPDATE companies SET settings = CAST(:s AS json) WHERE id = CAST(:c AS uuid)"),
                 {"s": dump_existing_json(company.settings), "c": str(company_id)})


def _numbering():
    """The numbering of the Documents module shipped with this release. A migration runs before
    any module loads, and the counters it converts are in this release's shape, so it imports
    the bundled copy whether or not Documents runs."""
    from celerp.modules.loader import BUNDLED_SOURCE_DIR

    folder = str(BUNDLED_SOURCE_DIR / "celerp-docs")
    if folder not in sys.path:
        sys.path.append(folder)
    from celerp_docs import sequences
    return sequences


def upgrade_counters_connection(conn, company_id) -> int:
    """Convert one company's counters on ``conn`` and return how many changed; a run after the
    conversion changes none and writes nothing."""
    company = _company(conn, company_id, lock=True)
    moved = _numbering().convert_stored_counters(company, business_today(company.settings.get("timezone")))
    if moved:
        _save(conn, company_id, company)
    return moved


def downgrade_refusal_connection(conn) -> str | None:
    """Why an older release cannot take this database's counters, or None."""
    cannot_go_back = _numbering().cannot_go_back
    for company_id in _companies(conn):
        if cannot_go_back(_company(conn, company_id)):
            return (f"Cannot downgrade: company {company_id} numbers documents by branch, authority range or "
                    "financial year, which the older release cannot do. Stay on this release, or change that "
                    "numbering back to one sequence per document type and try again.")
    return None


def downgrade_counters_connection(conn) -> None:
    """Every company's counters back in the old shape on ``conn`` (the refusal is asked first)."""
    restore_stored_counters = _numbering().restore_stored_counters
    for company_id in _companies(conn):
        company = _company(conn, company_id, lock=True)
        if restore_stored_counters(company):
            _save(conn, company_id, company)
