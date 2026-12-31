"""Build this cycle's model-vs-actual derive spec from the previous cycle's (replaces the hand-edited mkspec scripts).

The cutoff, the window tag and every input path are parameters.  A strategy whose epoch ended before the
previous cutoff was shut down: its ops are dropped and the previous artifact carries it.  Notes are cycle
narrative and are never carried.  The port files themselves are computed elsewhere; a missing one refuses.
"""

from __future__ import annotations

import argparse
import copy
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import re
from typing import Any

# window chains the previous full window with one new epoch; the others are re-derived in place
CHAINED = ("p123-eu", "p123-ai-factor", "qsi")


def _bump(name: str) -> str:
    return re.sub(r"E(\d+)$", lambda m: f"E{int(m[1]) + 1}", name)


def _next_start(previous_end: date, previous_start: date) -> date:
    day = previous_end + timedelta(days=1)
    # a strategy whose epochs open on a Saturday counts calendar days; the others open on a weekday
    while previous_start.weekday() < 5 and day.weekday() >= 5:
        day += timedelta(days=1)
    return day


def build(
    previous: dict[str, Any], cutoff: str, tag: str
) -> tuple[dict[str, Any], list[str]]:
    """The new recipe (without pins) and the input keys it reads."""

    recipe = copy.deepcopy(previous["recipe"])
    extends = [op for s in recipe["strategies"] for op in s["ops"] if "end" in op]
    previous_cutoff = max(op["end"] for op in extends)
    if cutoff <= previous_cutoff:
        raise ValueError(f"cutoff {cutoff} is not after {previous_cutoff}")
    used = {recipe["base_input"], recipe["ledger_input"]}
    for strategy in recipe["strategies"]:
        ops = [o for o in strategy["ops"] if o["op"] != "append_notes"]
        epoch = next(o for o in ops if "end" in o)
        if epoch["end"] < previous_cutoff:
            strategy["ops"] = []
            continue
        if strategy["strategy_id"] in CHAINED:
            old_base, old_path = epoch["base_window"], epoch["epoch_path"]
            start = _next_start(
                date.fromisoformat(epoch["end"]), date.fromisoformat(epoch["start"])
            )
            epoch.update(
                base_window=epoch["full_window"],
                full_window=epoch["full_window"].rsplit("_", 1)[0] + f"_{tag}",
                new_window=_bump(epoch["new_window"]),
                epoch_path=_bump(old_path),
                start=start.isoformat(),
                label=f"Epoch {start.isoformat()} to cutoff",
            )
            for key in ("columns", "columns_prefix"):
                if key in epoch["components"]:
                    epoch["components"][key] = epoch["components"][key].replace(
                        old_path, epoch["epoch_path"]
                    )
            for op in ops:
                if op["op"] == "window_bridge":
                    op["drop_windows"] = [
                        epoch["base_window"] if w == old_base else w
                        for w in op["drop_windows"]
                    ]
        epoch["end"] = cutoff
        strategy["ops"] = ops
        used.add(epoch["input"])
    return recipe, sorted(used)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous-spec", type=Path, required=True)
    parser.add_argument("--cutoff", required=True)
    parser.add_argument(
        "--tag", required=True, help="suffix of the new chained windows"
    )
    parser.add_argument("--audit-written", required=True)
    parser.add_argument("--input", action="append", default=[], metavar="KEY=PATH")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    previous = json.loads(args.previous_spec.read_bytes())
    recipe, used = build(previous, args.cutoff, args.tag)
    given = dict(item.split("=", 1) for item in args.input)
    # the label wording is a declaration: without it the labels stay long, which fails nothing
    recipe.pop("labels_input", None)
    if "labels" in given and Path(given["labels"]).is_file():
        recipe["labels_input"] = "labels"
        used = sorted({*used, "labels"})
    else:
        print("WARNING: no label declaration: component labels are not shortened")
    missing = [k for k in used if k not in given or not Path(given[k]).is_file()]
    if missing:
        raise SystemExit(
            "model-vs-actual-spec: FAIL: missing --input " + ", ".join(missing)
        )
    spec = {
        **previous,
        "audit_written": args.audit_written,
        "recipe": recipe,
        "inputs": {
            k: {
                "path": str(Path(given[k]).resolve()),
                "sha256": hashlib.sha256(Path(given[k]).read_bytes()).hexdigest(),
                "ref_label": Path(given[k]).name,
            }
            for k in used
        },
    }
    with args.out.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(spec, handle, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
