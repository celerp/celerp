# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: BUSL-1.1
"""The checks that hold a governed issue (a document under a tax authority obligation)
before a number is claimed."""
from __future__ import annotations


def mismatched_modules() -> list[str]:
    """The modules whose ``tax_compliance`` entries are unread because the pack admission
    refuses them (``celerp.modules.pack_admission``), sorted."""
    from celerp.compliance.entries import SLOT

    return list(SLOT.registry().refused)
