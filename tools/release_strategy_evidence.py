"""Selected strategy evidence and its return targets for one cycle (formerly the hand-run "L0" script).

``release_strategy_evidence.py CONFIG.json`` writes the targets CSV and the evidence JSON the
config names, create-only.  The cycle recipe writes the config."""

import csv
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import io
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any

import pyarrow.parquet as pq  # type: ignore[import-untyped]

from quant_engine.core import canonical_json_bytes, check_entry_interpreter

import portfolio_target_series as t


def rd(p: str | Path) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(Path(p).read_bytes().decode(), newline="")))


def ser(o: Any) -> bytes:
    return json.dumps(o, indent=1, sort_keys=True, ensure_ascii=True).encode()


def main(argv: list[str] | None = None) -> int:
    refused = check_entry_interpreter(
        "the strategy evidence", "release-strategy-evidence"
    )
    if refused is not None:
        return refused
    cfg = json.loads(Path((argv or sys.argv[1:])[0]).read_bytes())

    OUT = Path(cfg["out_dir"])
    OUT.mkdir(parents=True, exist_ok=True)
    MXS, QBS = cfg["nav_book"]["series"], cfg["fund_book"]["series"]
    # base = reference returns file minus the two replaced series (README-L0-R3: all other series carried byte-identical)
    ref_rows = rd(cfg["reference_targets"])
    base = [r for r in ref_rows if r["series_id"] not in {MXS, QBS}]
    base_path = OUT / "base_clean.csv"
    base_path.write_bytes(t.target_bytes(base))
    print("base rows", len(base), hashlib.sha256(base_path.read_bytes()).hexdigest())

    # Matrixport (mx_row.py)
    m = cfg["nav_book"]
    run = Path(m["run_dir"])
    mx_targets, mx_proof = t.build_matrixport_targets(
        base_path,
        Path(m["generation_json"]),
        run / "csv/nav_daily.csv",
        run / "csv/holdings.csv",
        run / "csv/subscription_details.csv",
        m["product_id"],
        MXS,
        admission_cutoff=date.fromisoformat(m["cutoff"]),
        daily_holdings_path=run / "csv/daily_holdings.csv",
    )
    mxproof = json.loads(mx_proof)

    # Quantbase (qb_row.py + qb_cut.py)
    q = cfg["fund_book"]
    S = Path(q["csv_dir"])
    old = json.loads(Path(cfg["format_template_evidence"]).read_bytes())
    tmpl = {s["strategy_id"]: s for s in old["strategies"]}
    qb_targets, qb_proof = t.build_quantbase_targets(
        base_path,
        Path(q["generation_json"]),
        S / "dashboard_Volatis_Strategy_pricehistory.csv",
        S / "account_activity.csv",
        q["book_id"],
        tmpl["volatis-strategy"]["strategy_name"],
    )
    qp = json.loads(qb_proof)
    qb = {
        "account": qp["coverage"],
        "evidence_layer": qp["evidence_layer"],
        "generation_id": qp["generation_id"],
        "generation_as_of_date": qp["generation_as_of_date"],
        "provider_id": qp["provider_id"],
        "sources": qp["sources"],
        "strategy_id": qp["strategy_id"],
        "strategy_name": qp["series_id"],
    }
    qrows = list(csv.DictReader(io.StringIO(qb_targets.decode(), newline="")))
    cutoff = q["cutoff"]
    keep = [r for r in qrows if not (r["series_id"] == QBS and r["date"] > cutoff)]
    dropped = [r["date"] for r in qrows if r["series_id"] == QBS and r["date"] > cutoff]
    vol = [r for r in keep if r["series_id"] == QBS]
    st = t.path_statistics(vol)
    acc = qb["account"]
    print("quantbase dropped dates", dropped)
    for k in (
        "cumulative_return",
        "current_drawdown",
        "maximum_drawdown",
        "observed_end",
        "observed_start",
        "return_observations",
    ):
        print(k, acc.get(k), "->", st.get(k))
        acc[k] = st[k]
    acc["nav_observations"] = len(vol) + 1
    qb = json.loads(canonical_json_bytes(qb))

    # merged returns file (merge_targets.py)
    mx_rows = [
        r
        for r in csv.DictReader(io.StringIO(mx_targets.decode(), newline=""))
        if r["series_id"] == MXS
    ]
    allr = sorted([*base, *mx_rows, *vol], key=lambda r: (r["series_id"], r["date"]))
    tb = t.target_bytes(allr)
    tp = OUT / cfg["targets_name"]
    tp.write_bytes(tb) if not tp.exists() else None
    print(
        "targets",
        len(base),
        len(mx_rows),
        len(vol),
        len(allr),
        hashlib.sha256(tb).hexdigest(),
    )

    # P123 (p123_row2.py)
    p = cfg["model_book"]
    g = Path(p["generation_dir"])
    ENT = p["provider_entity_id"]
    f = {
        r["field"]: r["value"]
        for r in pq.read_table(
            g / "tables/har_managed_performance.parquet",
            columns=["_entity_id", "field", "value"],
        ).to_pylist()
        if str(r["_entity_id"]) == ENT
    }
    d0 = date.fromisoformat(f["date"])
    d1 = date.fromisoformat(f["dateLast"])
    cal = []
    x = d0
    while x <= d1:
        if x.weekday() < 5:
            cal.append(x)
        x += timedelta(days=1)
    data = json.loads(f["data"], parse_float=Decimal, parse_int=Decimal)
    assert len(cal) == len(data), (len(cal), len(data))
    prows = [
        {
            "date": cal[i].isoformat(),
            "return": format((data[i][1] / data[i - 1][1] - 1).normalize(), "f"),
        }
        for i in range(1, len(data))
    ]
    acct = [r for r in ref_rows if r["series_id"] == "AI Factor [P123]"]
    ov = t.overlap_reconciliation(acct, prows)
    if cfg.get("legacy_tracking_error"):
        # reproduction-only: the R3-era formula (population stdev x sqrt(252)); main now uses sample stdev x effective periods (#904 item 13)
        _a = {r["date"]: float(r["return"]) for r in acct}
        _p = {r["date"]: float(r["return"]) for r in prows}
        _c = sorted(set(_a) & set(_p))
        ov["annualized_tracking_error"] = format(
            statistics.pstdev([_a[d] - _p[d] for d in _c]) * math.sqrt(252), ".12g"
        )
    snap = t.portfolio123_snapshot(
        g / "tables/har_account_metadata.parquet", p["account_entity_id"]
    )
    pstats = t.path_statistics(
        [
            {
                **r,
                "series_id": "x",
                "evidence_layer": "PROVIDER_LIVE",
                "return_basis": "OBSERVED",
                "return_type": "TOTAL",
                "cost": "",
            }
            for r in prows
        ]
    )
    prov = {
        **pstats,
        "entity_id": ENT,
        "model_entity_id": tmpl["p123-ai-factor"]["provider"]["model_entity_id"],
    }
    # json round-trip as the original scripts did (they wrote sort_keys json then re-read)
    ov = json.loads(json.dumps(ov, sort_keys=True))
    snap = json.loads(json.dumps(snap, sort_keys=True))
    prov = json.loads(json.dumps(prov, sort_keys=True))

    # assemble.py
    pm = json.loads((g / "generation.json").read_bytes())
    arts = {a["artifact_id"]: a for a in pm["artifacts"]}
    ai = json.loads(json.dumps(tmpl["p123-ai-factor"]))
    ai["generation_id"] = pm["generation_id"]
    ai["generation_as_of_date"] = pm["as_of_date"]
    ai["current_snapshot"] = snap
    ai["overlap"] = ov
    ai["provider"] = prov
    ai["sources"] = {
        "equity_curve": {
            k: arts["tables/har_equity_curve.parquet"][k]
            for k in ("artifact_id", "sha256", "size_bytes")
        },
        "account_metadata": {
            k: arts["tables/har_account_metadata.parquet"][k]
            for k in ("artifact_id", "sha256", "size_bytes")
        },
    }
    eu = json.loads(json.dumps(tmpl["p123-eu"]))
    eu["generation_id"] = pm["generation_id"]
    eu["generation_as_of_date"] = pm["as_of_date"]
    mx = {
        "account": mxproof["coverage"],
        "evidence_layer": "ACCOUNT_LIVE",
        "generation_as_of_date": mxproof["generation_as_of_date"],
        "generation_id": mxproof["generation_id"],
        "provider_id": m["provider_id"],
        "sources": mxproof["sources"],
        "strategy_id": "robuxio-crypto",
        "strategy_name": mxproof["series_id"],
    }
    strategies = sorted([ai, eu, mx, qb], key=lambda s: s["strategy_id"])
    out = {
        "as_of_date": max(s["generation_as_of_date"] for s in strategies),
        "schema_version": 1,
        "strategies": strategies,
    }
    b = ser(out)
    ep = OUT / cfg["evidence_name"]
    if ep.exists() and ep.read_bytes() != b:
        raise SystemExit(f"{ep} exists with other bytes")
    ep.write_bytes(b)
    print(ep, hashlib.sha256(b).hexdigest(), len(b))
    print("targets_sha256", hashlib.sha256(tp.read_bytes()).hexdigest())

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
