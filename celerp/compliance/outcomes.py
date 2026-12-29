# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The statutory outcome grid: each operation kind against each answer the tax authority can
give, with the operation's final state, the document's state, the page text (in English, with
the test authority's message) and the action that applies it (T2). scripts/build_outcome_grid.py
writes it to docs/compliance/outcome-grid.md; test_outcome_grid_cell runs every cell.

An answer the call does not allow (cancelled to a send, accepted to a cancel) leaves the
operation sent and queried. A refused cancel is answered as rejected. Return and delivery have
no posting step, so a refusal after the answer cannot happen to them."""
from __future__ import annotations

KINDS = ("invoice", "void", "return", "delivery")
ANSWERS = ("accepted", "rejected", "cancelled", "refused_cancel", "outcome_unknown", "tail_refusal")

_TEST = "test_outcome_grid_cell"
_UNKNOWN = "No answer from the tax authority yet"
_APPLY = "celerp_docs.statutory._apply"
_VOID = "celerp_docs.statutory._apply_void"
_DELIVERY = "celerp_docs.statutory._apply_delivery"
_RETURN = "celerp.compliance.returns._authority"
_UNALLOWED = "celerp.compliance.scheduler: answer not allowed for the call; stays sent and is queried"


def _cell(operation: str, document: str, page: str, t2: str) -> dict:
    return {"operation": operation, "document": document, "page": page, "t2": t2, "test": _TEST}


GRID: dict[tuple[str, str], dict] = {
    ("invoice", "accepted"): _cell("accepted", "issued", "Accepted by the tax authority",
                                   f"{_APPLY}: authority ids kept, then post_accepted"),
    ("invoice", "rejected"): _cell("rejected", "draft", "Rejected by the tax authority: Buyer TIN not registered",
                                   f"{_APPLY}: legal facts cleared, number void, message kept"),
    ("invoice", "cancelled"): _cell("sent", "draft", "Sending to the tax authority", _UNALLOWED),
    ("invoice", "refused_cancel"): _cell(
        "rejected", "draft", "Rejected by the tax authority: The authority refused the cancellation",
        f"{_APPLY}: legal facts cleared, number void, message kept"),
    ("invoice", "outcome_unknown"): _cell("outcome_unknown", "draft", _UNKNOWN, f"{_APPLY}: marked outcome_unknown"),
    ("invoice", "tail_refusal"): _cell("accepted", "draft", "Accepted by the tax authority; not posted",
                                       f"{_APPLY}: post_accepted refused, posting_refused recorded"),
    ("void", "accepted"): _cell("sent", "issued", "Cancelling with the tax authority", _UNALLOWED),
    ("void", "rejected"): _cell("rejected", "issued",
                                "The tax authority refused the cancellation: Buyer TIN not registered",
                                f"{_VOID}: cancel_refused recorded, document stays issued"),
    ("void", "cancelled"): _cell("cancelled", "void", "Cancelled by the tax authority",
                                 f"{_VOID}: void_document with the operation"),
    ("void", "refused_cancel"): _cell(
        "rejected", "issued", "The tax authority refused the cancellation: The authority refused the cancellation",
        f"{_VOID}: cancel_refused recorded, document stays issued"),
    ("void", "outcome_unknown"): _cell("outcome_unknown", "issued", _UNKNOWN, f"{_VOID}: marked outcome_unknown"),
    ("void", "tail_refusal"): _cell("cancelled", "issued", "Cancelled by the tax authority; not voided",
                                    f"{_VOID}: void_document refused, void_refused recorded"),
    ("return", "accepted"): _cell("accepted", "filed", "Accepted by the tax authority", f"{_RETURN}: shown accepted"),
    ("return", "rejected"): _cell("rejected", "filed",
                                  "Rejected by the tax authority: Box 27 does not match the records",
                                  f"{_RETURN}: shown rejected with the message"),
    ("return", "cancelled"): _cell("sent", "filed", "Sending to the tax authority", _UNALLOWED),
    ("return", "refused_cancel"): _cell("rejected", "filed",
                                        "Rejected by the tax authority: Box 27 does not match the records",
                                        f"{_RETURN}: shown rejected with the message"),
    ("return", "outcome_unknown"): _cell("outcome_unknown", "filed", _UNKNOWN, f"{_RETURN}: shown with no answer"),
    ("return", "tail_refusal"): _cell("accepted", "filed", "Accepted by the tax authority",
                                      f"{_RETURN}: shown accepted (no posting step)"),
    ("delivery", "accepted"): _cell("accepted", "issued", "Delivered through the tax authority network",
                                    f"{_DELIVERY}: delivery state kept"),
    ("delivery", "rejected"): _cell("rejected", "issued",
                                    "Delivery refused by the tax authority: Buyer TIN not registered",
                                    f"{_DELIVERY}: delivery state and message kept"),
    ("delivery", "cancelled"): _cell("sent", "issued", "Sending to the tax authority", _UNALLOWED),
    ("delivery", "refused_cancel"): _cell(
        "rejected", "issued", "Delivery refused by the tax authority: The authority refused the cancellation",
        f"{_DELIVERY}: delivery state and message kept"),
    ("delivery", "outcome_unknown"): _cell("outcome_unknown", "issued", _UNKNOWN,
                                           f"{_DELIVERY}: delivery state kept"),
    ("delivery", "tail_refusal"): _cell("accepted", "issued", "Delivered through the tax authority network",
                                        f"{_DELIVERY}: delivery state kept (no posting step)"),
}
