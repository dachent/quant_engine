"""Shorten component/window/epoch `label` strings in a model-vs-actual audit input (panel payload budget).
Only `label` string values under strategies[] change; ids, tags, numbers, sources, notes untouched.
Usage: relabel_short.py IN OUT MANIFEST"""

import hashlib
import json
import re
import sys

SHORT = {
    "Leverage line on the account's own realised path (1.0x counterfactual)": "Leverage on account path (1.0x counterfactual)",
    "Held names vs model (replication, rounding, sizing ex cash)": "Held names vs model (replication, sizing)",
    "Execution (fills vs same-day close)": "Execution (fills vs close)",
    "Currency of cash and debit balances (IBKR reported, composition unverified)": "Cash/debit currency (IBKR, unverified)",
    "Held names vs model (models, epochs, book link)": "Held names (models, epochs, book)",
    "Composition (right models, different epochs)": "Composition (epochs)",
    "Compounding of the linked days": "Compounding, linked days",
    "Commissions (per ticket)": "Commissions",
    "Gap against the vendor net series (0.058%/wk slippage layer)": "Gap vs vendor net (0.058%/wk slippage)",
    "Leverage / gross exposure (model basis)": "Leverage / gross exposure",
    "Compounding of the linked windows": "Compounding, linked windows",
    "Unreconciled daily remainder (flows, rounding)": "Unreconciled daily remainder",
    "Margin interest (Schwab, observed)": "Margin interest (Schwab)",
    "Leverage (gross over NAV above 1)": "Leverage (gross/NAV above 1)",
    "Off-model, dividends, fees, other": "Off-model, dividends, fees",
    "Leverage (borrowing, cash drag, interest; no FX)": "Leverage (borrowing, cash, interest)",
    "Audit residual (dividends, intraday, price, NAV)": "Audit residual",
    "Execution, gross of commissions": "Execution, gross",
    "Delay, missed legs, early exits": "Delay, missed legs, exits",
    "Comparator source (independent minus vendor)": "Comparator source",
    "Held names vs model (substitution, rounding)": "Held names (substitution)",
    "Cash drag and margin interest": "Cash drag, margin interest",
    "Held names vs model (price, cross term, dividends)": "Held names (price, cross, dividends)",
    "FX: held-book currencies vs model EUR, FX on cash": "FX: book vs model EUR, cash",
    "Broker interest paid and received": "Broker interest",
    "Held names vs model (names and sizing)": "Held names (names, sizing)",
    "Margin interest and fees": "Margin interest, fees",
    "Compounding (weekly sums vs chained)": "Compounding (sums vs chained)",
    "FX (EUR translation, cash currency)": "FX (EUR, cash currency)",
    "Borrowing (stock weight above 1.0)": "Borrowing (weight above 1.0)",
    "Cash drag (stock weight below 1.0)": "Cash drag (weight below 1.0)",
    "Cash (invested share below target)": "Cash (below target)",
    "Cash / underinvestment": "Cash / underinvestment",
    "Execution timing and skipped legs": "Timing, skipped legs",
    "Account vs SPXL adjusted close while both long, to 2026-11-16 (dividends, fees, rounding)": "Account vs SPXL adj close while both long, to 2026-11-16",
    "Subscription outside NAV (accrual, list price, paid price unresolved)": "Subscription outside NAV (unresolved)",
    "Whole-share idle cash (product multiple cancels: SPXL both sides)": "Whole-share idle cash (SPXL both sides)",
    "Held names vs book 1853536 (holdings, non-book names, dividends)": "Held names vs book 1853536",
    "Owner-complete: dividends in account cash less unfunded fees": "Owner-complete: dividends less unfunded fees",
    "Cash buffer / whole-share sizing (inside the execution line)": "Cash buffer / whole-share sizing",
    "Execution (fills vs same-day close = P123 book trade price)": "Execution (fills vs close = P123 book price)",
    "Embedded carry inside the 3x ETFs (memo, never in the line)": "Embedded carry in 3x ETFs (memo)",
    "Execution (fills vs model; delayed exits, e.g. 2026-07-24)": "Execution (fills vs model; delayed exits)",
    "Ledger items: fees, interest, dividends vs TR-implied": "Ledger items vs TR-implied",
    "Dividends not credited to NAV (paid to account cash)": "Dividends not credited to NAV",
    "Aligned window to 2026-09-11 (measured), 295 calendar days inclusive (211 observations)": "Aligned window to 2026-09-11 (measured), 295 days (211 obs)",
    "Tracking of the product against the reference, excluding the February rejection": "Tracking vs reference ex February rejection",
    "Dividends earned by the model but not credited to the fund NAV": "Dividends earned, not credited to fund NAV",
    "Matrixport performance fee drag (NAV vs before-fee NAV)": "Matrixport performance fee drag",
    "Held names vs book (price, dividends)": "Held names vs book",
}
for _p in ("QSI", "TT"):
    for _c in (
        "linking",
        "other",
        "model_reference",
        "composition",
        "commissions",
        "execution",
        "leverage",
        "timing",
    ):
        SHORT[f"{_p} epoch: {_c}"] = f"{_p} {_c}"
SHORT2 = {
    "Compounding, linked days": "Linked days",
    "Compounding, linked windows": "Linked windows",
    "Unreconciled daily remainder": "Daily remainder",
    "Cash drag, margin interest": "Cash, interest",
    "Off-model, dividends, fees": "Off-model, fees",
    "Delay, missed legs, exits": "Delay, missed, exits",
    "Leverage on account path (1.0x counterfactual)": "Account-path leverage",
    "Leverage on account path": "Account-path leverage",
    "Early exit / underweight": "Early exit",
    "Cash / underinvestment": "Cash",
    "Margin interest, fees": "Interest, fees",
    "Held names vs model": "Held names, model",
    "Held names": "Names vs model",
    "Missed / partial legs": "Missed legs",
    "EUR model translated to USD": "EUR model to USD",
    "Accrual changes": "Accruals",
    "Delay / cadence": "Delay",
    "Leverage / gross exposure": "Leverage, gross",
    "Withholding tax": "Withholding",
    "Fill price vs open": "Fill vs open",
    "Connection vs book": "Book link",
}


def p2(label):
    if label.startswith(("Epoch ", "Aligned ", "Owner ", "Account vs")):
        return label
    m = re.match(r"^(.*?) \(.*\)$", label)
    return m.group(1) if m and len(label) > 18 else label


def f(label):
    label = label.replace(" calendar days inclusive", " days").replace(
        " observations)", " obs)"
    )
    label = p2(SHORT.get(label, label))
    return SHORT2.get(label, label)


if __name__ == "__main__":
    src, dst, man = sys.argv[1:4]
    raw = open(src, "rb").read()
    a = json.loads(raw.decode("utf-8"))
    n = [0]

    def walk(x):
        if isinstance(x, dict):
            for k, y in x.items():
                if k == "label" and isinstance(y, str):
                    z = f(y)
                    if z != y:
                        n[0] += 1
                        x[k] = z
                else:
                    walk(y)
        elif isinstance(x, list):
            for y in x:
                walk(y)

    walk(a["strategies"])
    out = json.dumps(a, indent=1).encode("utf-8")
    open(dst, "wb").write(out)
    m = {
        "artifact": "model-vs-actual-audit-bridges-relabel-short-manifest",
        "input_sha256": hashlib.sha256(raw).hexdigest(),
        "script_sha256": hashlib.sha256(open(__file__, "rb").read()).hexdigest(),
        "labels_changed": n[0],
        "output": {"bytes": len(out), "sha256": hashlib.sha256(out).hexdigest()},
    }
    open(man, "w", encoding="utf-8", newline="\n").write(
        json.dumps(m, indent=1, sort_keys=True) + "\n"
    )
    print(m["labels_changed"], m["output"])
