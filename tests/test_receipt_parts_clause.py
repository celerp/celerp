# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary

"""Every read of the unmatched payments of one provider payment (the whole payment and each
share of it) goes through payments._parts_of: the clause is written once, so no read matches
the shares of a payment by a prefix of its own."""

from __future__ import annotations

import re

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from celerp.models.payment_closure import UnmatchedPayment
from celerp.services.payments import _parts_of
from shipped_sources import shipped_sources

# A prefix match on an unmatched payment's reference, however it is spelt.
_PREFIX = re.compile(r"UnmatchedPayment\.reference\s*\.\s*(startswith|like|ilike|contains|op)\s*\(")


def test_the_parts_of_a_receipt_are_matched_in_one_place():
    hits = [f"{rel}:{n}" for rel, path in shipped_sources()
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if _PREFIX.search(line)]
    assert len(hits) == 1 and hits[0].startswith("celerp/services/payments.py:"), hits


def test_the_parts_of_a_receipt_are_the_whole_payment_and_its_shares_only():
    engine = create_engine("sqlite://")
    UnmatchedPayment.__table__.create(engine)
    with Session(engine) as session:
        for reference in ("pi_1", "pi_1:in_a", "pi_1:balance", "pi_10", "pi_10:in_a", "pi_%:in_a", "xpi_1"):
            session.execute(UnmatchedPayment.__table__.insert().values(
                reference=reference, **{c.name: _filler(c) for c in UnmatchedPayment.__table__.columns
                                        if c.name != "reference" and not c.nullable and c.default is None
                                        and c.server_default is None}))
        assert sorted(session.scalars(select(UnmatchedPayment.reference).where(_parts_of("pi_1")))) == [
            "pi_1", "pi_1:balance", "pi_1:in_a"]
        assert sorted(session.scalars(select(UnmatchedPayment.reference).where(_parts_of("pi_%")))) == [
            "pi_%:in_a"]


def _filler(column):
    python_type = column.type.python_type
    return {str: "x", int: 0, bool: False}.get(python_type, python_type())
