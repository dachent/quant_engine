"""Apply a declared old->new component label table to a model-vs-actual audit input.
Only window component `label` strings change; ids, tags, numbers, sources, notes untouched.
Usage: relabel.py IN OUT MANIFEST"""

import hashlib
import json
import sys
import collections

TABLE = {
    "Held names vs model (right models, other epochs; connection vs book)": "Held names vs model (models, epochs, book link)",
    "Held names vs model (replication, rounding/drift/sizing ex cash)": "Held names vs model (replication, rounding, sizing ex cash)",
    "Commissions (observed per ticket)": "Commissions (per ticket)",
    "Audit residual (dividend timing, intraday, price source, NAV timing)": "Audit residual (dividends, intraday, price, NAV)",
    "Leverage / gross exposure (on model returns)": "Leverage / gross exposure (model basis)",
    "Cash / underinvestment and margin interest": "Cash drag and margin interest",
    "Leverage line (borrowing, cash drag, interest; FX excluded)": "Leverage (borrowing, cash drag, interest; no FX)",
    "Off-model names, dividends, fees, other": "Off-model, dividends, fees, other",
    "Comparator source (independent minus vendor series)": "Comparator source (independent minus vendor)",
    "Held names vs model (substitution, rounding/drift)": "Held names vs model (substitution, rounding)",
    "Leverage exposure (gross over NAV above 1)": "Leverage (gross over NAV above 1)",
    "Compounding interaction (weekly sums vs chained)": "Compounding (weekly sums vs chained)",
    "Unreconciled daily remainder (flow booking day, rounding)": "Unreconciled daily remainder (flows, rounding)",
    "FX line (EUR translation and currency of cash)": "FX (EUR translation, cash currency)",
    "Compounding of the two linked windows": "Compounding of the linked windows",
    "FX: held-book currencies vs the model EUR move, and FX on cash": "FX: held-book currencies vs model EUR, FX on cash",
    "Account vs SPXL adjusted-close return while both are long, to 2026-11-16 (dividends, fees, rounding)": "Account vs SPXL adjusted close while both long, to 2026-11-16 (dividends, fees, rounding)",
    "QSI epoch component: linking": "QSI epoch: linking",
    "QSI epoch component: other": "QSI epoch: other",
    "QSI epoch component: model_reference": "QSI epoch: model_reference",
    "QSI epoch component: composition": "QSI epoch: composition",
    "QSI epoch component: commissions": "QSI epoch: commissions",
    "QSI epoch component: execution": "QSI epoch: execution",
    "QSI epoch component: leverage": "QSI epoch: leverage",
    "QSI epoch component: timing": "QSI epoch: timing",
    "TT epoch component: composition": "TT epoch: composition",
    "TT epoch component: execution": "TT epoch: execution",
    "TT epoch component: leverage": "TT epoch: leverage",
    "TT epoch component: timing": "TT epoch: timing",
    "TT epoch component: other": "TT epoch: other",
}
if __name__ == "__main__":
    src, dst, man = sys.argv[1:4]
    raw = open(src, "rb").read()
    a = json.loads(raw.decode("utf-8"))
    used = collections.Counter()
    for s in a["strategies"]:
        for w in s["windows"]:
            seen = collections.defaultdict(set)
            for c in w["components"]:
                if c["label"] in TABLE:
                    used[c["label"]] += 1
                    c["label"] = TABLE[c["label"]]
                seen[c["component_id"]].add(c["label"])
    # no two different old labels may collapse onto one new label
    inv = collections.defaultdict(set)
    for o, n in TABLE.items():
        inv[n].add(o)
    assert all(len(v) == 1 for v in inv.values()), "table collapses labels"
    out = json.dumps(a, indent=1).encode("utf-8")
    open(dst, "wb").write(out)
    m = {
        "artifact": "model-vs-actual-audit-bridges-relabel-manifest",
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "script_sha256": hashlib.sha256(open(__file__, "rb").read()).hexdigest(),
        "labels_changed_items": sum(used.values()),
        "table": TABLE,
        "table_use_counts": dict(used),
        "output": {"bytes": len(out), "sha256": hashlib.sha256(out).hexdigest()},
    }
    open(man, "w", encoding="utf-8", newline="\n").write(
        json.dumps(m, indent=1, sort_keys=True) + "\n"
    )
    print(m["labels_changed_items"], m["output"])
