"""Merge duplicate component ids inside each window of a derived model-vs-actual audit input.

extend_epoch appends a full window as (carried components + new epoch components + linking), so a
component id can appear twice. This script sums pp per component_id inside each window (4 dp, as the
derive tool rounds), keeps the weakest origin tag (I < D < O), ORs `estimated`, keeps the first
non-null replacing_pull and the first item's source_ref. Windows, epochs, returns, gaps and notes
are untouched; per-window closure is re-checked against closure_tolerance_pp before writing.
Usage: merge_full_windows.py IN OUT MANIFEST   (IN's sha256 is recorded in MANIFEST)
"""

import copy
import hashlib
import json
import math
import sys

RANK = {"I": 0, "D": 1, "O": 2}
src, dst, man = sys.argv[1:4]
raw = open(src, "rb").read()
a = json.loads(raw.decode("utf-8"))
tol = float(a["closure_tolerance_pp"])
merged = 0
changed = []
kept = []
for s in a["strategies"]:
    for w in s["windows"]:
        by = {}
        out = []
        kinds = {}
        for c in w["components"]:
            kinds.setdefault(c["component_id"], set()).add(c.get("usd") is None)
        keep_apart = {cid for cid, k in kinds.items() if len(k) > 1} | (
            {"linking"} & set(kinds)
        )  # linking rows keep their own source_ref columns
        kept += [
            f"{s['strategy_id']}/{w['window_id']}/{cid}" for cid in sorted(keep_apart)
        ]  # staged usd mixed with unpriced rows: not merged
        for c in w["components"]:
            cid = c["component_id"]
            if cid in keep_apart:
                out.append(copy.deepcopy(c))
                continue
            if cid in by:
                m = by[cid]
                m["pp"] = round(m["pp"] + c["pp"], 4)
                merged += 1
                if RANK[c["origin_tag"]] < RANK[m["origin_tag"]]:
                    m["origin_tag"] = c["origin_tag"]
                m["estimated"] = bool(m["estimated"] or c["estimated"])
                if m.get("usd") is None and c.get("usd") is None:
                    pass
                elif m.get("usd") is not None and c.get("usd") is not None:
                    m["usd"] = round(m["usd"] + c["usd"], 2)
                else:
                    raise AssertionError("mixed usd")
                if m.get("replacing_pull") is None:
                    m["replacing_pull"] = c.get("replacing_pull")
            else:
                by[cid] = copy.deepcopy(c)
                out.append(by[cid])
        if len(out) != len(w["components"]):
            changed.append(f"{s['strategy_id']}/{w['window_id']}")
        w["components"] = out
        gap = w["account_return_pct"] - w["model_return_pct"]
        resid = gap - sum(x["pp"] for x in out)
        assert math.isfinite(resid) and abs(resid) <= tol, (
            s["strategy_id"],
            w["window_id"],
            resid,
        )
out_raw = json.dumps(a, indent=1).encode("utf-8")
open(dst, "wb").write(out_raw)
m = {
    "artifact": "model-vs-actual-audit-bridges-merge-manifest",
    "input_sha256": hashlib.sha256(raw).hexdigest(),
    "script_sha256": hashlib.sha256(open(__file__, "rb").read()).hexdigest(),
    "merged_items": merged,
    "kept_apart_mixed_usd": kept,
    "windows_changed": changed,
    "output": {"bytes": len(out_raw), "sha256": hashlib.sha256(out_raw).hexdigest()},
}
open(man, "w", encoding="utf-8", newline="\n").write(
    json.dumps(m, indent=1, sort_keys=True) + "\n"
)
print(merged, m["output"])
