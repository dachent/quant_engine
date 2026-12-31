"""Carry the Volatis ALL_cutoff dollar columns to the D cutoff (input-only change, same method as r3f mkinput_r3f.py).

Dollar basis: flow-weighted terminal values of the ordered counterfactual chains (the audit's
waterfall_dollars.csv convention), from the Volatis port raw output (Vd, levels, flows).
S = audit chain values at 2026-09-17 (waterfall_dollars.csv, unchanged since r3f).
Usage: volatis_usd.py ART_IN RAW_OUT ART_OUT MANIFEST
Fills `usd` on the ALL_cutoff components whose usd is null (the extension rows) and moves audit_gap_usd by the
terminal-basis change; asserts the replayed NAV chain ends at the ledger NAV and that the window closes in dollars.
"""

import hashlib
import json
import math
import sys

src, rawp, dst, man = sys.argv[1:5]
raw_in = open(src, "rb").read()
a = json.loads(raw_in)
o = json.load(open(rawp, encoding="utf-8"))
e = o["cutoff_exe"]
N0 = o["nav_start"]
V = list(o["Vd"].values())
S = [65358.2, 65429.66, 61918.23, 60522.06, 60498.92, 59092.28]
ln = [e["model_signal_ln_pp"]]
for k in (
    "exec_ln_pp",
    "dividends_not_in_NAV_ln_pp",
    "cash_buffer_sizing_marking_ln_pp",
    "infund_fee_sells_ln_pp",
):
    ln.append(ln[-1] + e[k])
g = [math.exp(x / 100) for x in ln]
T0 = S[0] * g[0] + (V[0] - N0 * g[0])
T = [S[k + 1] * g[k] + (V[k] - N0 * g[k]) for k in range(5)]
assert abs(T[4] - o["nav_end"]) < 0.01, (T[4], o["nav_end"])
gap = T[4] - T0
inc = [
    T[0] - T0 - (S[1] - S[0]),
    T[1] - T[0] - (S[2] - S[1]),
    T[2] - T[1] - (S[3] - S[2]),
    T[3] - T[2] - (S[4] - S[3]),
    T[4] - T[3] - (S[5] - S[4]),
]
r1, r2 = e["R1_cash_buffer_sizing_ln_pp"], e["R2_nav_marking_vs_yahoo_close_ln_pp"]
buf = inc[3] * r1 / (r1 + r2)
mark = inc[3] - buf
usd = {
    "execution": inc[1],
    "fees_other": inc[2],
    "other": buf,
    "timing": mark + inc[0],
    "interest_fees": inc[4],
    "linking": 0.0,
}
v = next(s for s in a["strategies"] if s["strategy_id"] == "volatis-strategy")
w = next(x for x in v["windows"] if x["window_id"] == "ALL_cutoff")
old_gap = w["audit_gap_usd"]
w["audit_gap_usd"] = round(old_gap + (gap - (S[5] - S[0])), 2)
filled = []
for c in w["components"]:
    if c["usd"] is None:
        c["usd"] = round(usd[c["component_id"]], 2)
        filled.append(c["component_id"])
tot = round(sum(c["usd"] for c in w["components"]), 2)
assert abs(w["audit_gap_usd"] - tot) <= 0.05, (w["audit_gap_usd"], tot)
out = json.dumps(a, indent=1).encode("utf-8")
open(dst, "wb").write(out)
m = {
    "artifact": "model-vs-actual-audit-bridges-volatis-usd-manifest",
    "input_sha256": hashlib.sha256(raw_in).hexdigest(),
    "raw_out_sha256": hashlib.sha256(open(rawp, "rb").read()).hexdigest(),
    "script_sha256": hashlib.sha256(open(__file__, "rb").read()).hexdigest(),
    "audit_gap_usd_old": old_gap,
    "audit_gap_usd_new": w["audit_gap_usd"],
    "sum_component_usd": tot,
    "usd_rows": {k: round(x, 2) for k, x in usd.items()},
    "filled_component_ids": filled,
    "output": {"bytes": len(out), "sha256": hashlib.sha256(out).hexdigest()},
}
open(man, "w", encoding="utf-8", newline="\n").write(
    json.dumps(m, indent=1, sort_keys=True) + "\n"
)
print(old_gap, "->", w["audit_gap_usd"], "sum", tot, m["usd_rows"], m["output"])
