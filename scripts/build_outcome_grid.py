# Copyright (c) 2026 Noah Severs
# SPDX-License-Identifier: LicenseRef-Proprietary
"""Write the statutory outcome grid (celerp/compliance/outcomes.py) to
docs/compliance/outcome-grid.md, the committed copy reviewers read.

    python scripts/build_outcome_grid.py           # write the file
    python scripts/build_outcome_grid.py --check   # exit 1 when the file differs
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "compliance" / "outcome-grid.md"


def render() -> str:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from celerp.compliance.outcomes import ANSWERS, GRID, KINDS

    lines = ["# Statutory outcome grid", "",
             "Written by scripts/build_outcome_grid.py from celerp/compliance/outcomes.py; do not edit.", "",
             "| Operation | Answer | Operation state | Document | Page text | Action (T2) | Test |",
             "|---|---|---|---|---|---|---|"]
    for kind in KINDS:
        for answer in ANSWERS:
            c = GRID[(kind, answer)]
            lines.append(f"| {kind} | {answer} | {c['operation']} | {c['document']} | {c['page']} | {c['t2']} "
                         f"| {c['test']} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    text = render()
    if "--check" in argv:
        return 0 if OUT.is_file() and OUT.read_text(encoding="utf-8") == text else 1
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
