"""Portfolio123 Trading System settings of the current pages against the last release's.  Warnings only.

``--previous`` and ``--live`` are folders of ``strategy_<id>_trading_system_settings.csv`` (``setting,value``).
Buy/sell rules and ranking are not compared.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import csv
from pathlib import Path

PATTERN = "strategy_*_trading_system_settings.csv"


def settings(path: Path) -> dict[str, str]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return {
            row["setting"].strip(): row["value"].strip()
            for row in csv.DictReader(handle)
        }


def compare(previous: Path, live: Path) -> list[str]:
    old = sorted(previous.glob(PATTERN))
    if not old:
        return [f"no {PATTERN} in {previous}: nothing was compared"]
    warnings = []
    for path in old:
        book = path.name.split("_")[1]
        if not (live / path.name).is_file():
            warnings.append(f"{book}: settings page not captured")
            continue
        before, now = settings(path), settings(live / path.name)
        warnings += [
            f"{book}: {key}: {before.get(key)!r} -> {now.get(key)!r}"
            for key in sorted(before.keys() | now.keys())
            if before.get(key) != now.get(key)
        ]
    return warnings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--live", type=Path, required=True)
    args = parser.parse_args(argv)
    for line in compare(args.previous, args.live):
        print(f"WARNING {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
