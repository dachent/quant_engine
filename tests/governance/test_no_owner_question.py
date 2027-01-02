"""A refresh never stops or waits on an owner ruling (owner, 2027-01-01).

A new case that cannot be decided from the data warns and states the gap; it does not ask.
Provider sign-ins and the owner's exports are not questions and are not covered here.
"""

from __future__ import annotations

import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
ASKS = re.compile(
    r"NEEDS_OWNER|PENDING_OWNER_ACCEPTANCE|OWNER_ACCEPTED|pending owner|needs? your decision|"
    r"declared? [^\n\"']{0,40}by hand|do you accept|"
    r"owner (must|needs to|has to|to) (decide|review|accept|confirm|approve)|"
    r"owner.s (direct )?approval of",
    re.IGNORECASE,
)


def _sources() -> list[Path]:
    return sorted(
        [
            *ROOT.glob("acceptance/**/*.py"),
            *ROOT.glob("acceptance/**/*.json"),
            *ROOT.glob("tools/release_*.py"),
            *ROOT.glob("tools/portfolio_*.py"),
            *ROOT.glob("contracts/release-*.json"),
            *ROOT.glob("packages/portfolio-ledger/src/**/*.py"),
            *ROOT.glob("apps/portfolio-control-panel/*.js"),
        ]
    )


def test_no_release_path_asks_the_owner() -> None:
    sources = _sources()
    assert len(sources) > 50
    asks = [
        f"{p.relative_to(ROOT).as_posix()}:{n}: {line.strip()[:120]}"
        for p in sources
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
        if ASKS.search(line)
    ]
    assert asks == []


def test_no_register_entry_is_owed_by_the_owner() -> None:
    register = json.loads(
        (ROOT / "acceptance/validate/unreachable.json").read_text(encoding="utf-8")
    )
    views = [
        e["owner_view"]
        for e in register.get("entries", register.get("unreachable", []))
        if isinstance(e, dict) and "owner_view" in e
    ]
    assert views
    assert [v["what"] for v in views if v.get("who", "").strip() == "Owner"] == []
    assert [v["what"] for v in views if "decision" in v] == []
