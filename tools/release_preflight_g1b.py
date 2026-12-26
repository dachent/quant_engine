"""G1 rows for the report's attribution contract and the decomposition's factor freshness (#884).

Each row calls the consumer's own check on the file the run will read, so the rule cannot drift from the
consumer: ``portfolio_report.check_implementation_return_attribution`` (R3 refusals 10, 11: an effect that is
legitimately unavailable, and the shape the producer really writes) and
``portfolio_decomposition.factor_freshness_findings`` (R3 refusal 14: factors 49 days old against the build's own
10-day limit, found by QA 47 minutes in). Two rows compare reused inputs with the cutoff: the public factor bundle
must hold the last published month, and no benchmark or model series may end early. PASS and FAIL only: a row whose input is not configured or not readable
is FAIL. The rows run after the prep chain has written the files; ``release_preflight`` lists them in ``ROW_TABLE``.

Run config keys: ``base_decomposition_spec`` and ``base_decomposition_source_root`` (the decomposition spec and the
root its sources are pinned under); optional ``implementation_policy_evidence`` (JSON file with the policy source
proof, needed only when the attribution file declares a policy-unavailable bridge).
"""

from __future__ import annotations

from datetime import date
import json
from pathlib import Path
from typing import Any

import release_driver as driver


def _config_path(run: driver.Run, key: str) -> Path:
    if key not in run.values:
        raise driver.Refusal(f"run config lacks {key!r}")
    path = Path(run.values[key])
    if not path.exists():
        raise driver.Refusal(f"{key} {path} does not exist")
    return path


def row_attribution_contract(run: driver.Run, env: Any) -> None:
    """R3 refusals 10, 11: the report builder's attribution contract accepts the prep-stage file."""

    import portfolio_report as report

    evidence = None
    if "implementation_policy_evidence" in run.values:
        evidence = json.loads(
            _config_path(run, "implementation_policy_evidence").read_text(
                encoding="utf-8"
            )
        )
    path = Path(run.expand("{impl_return_attribution}"))
    if not path.is_file():
        raise driver.Refusal(f"attribution file {path} is not written yet")
    if "requested_as_of" not in run.values:
        raise driver.Refusal("run config lacks requested_as_of")
    try:
        report.check_implementation_return_attribution(
            path,
            portfolio_as_of=run.values["requested_as_of"],
            expected_policy_evidence=evidence,
        )
    except report.ReportValidationError as exc:
        raise driver.Refusal(f"attribution contract: {exc}") from exc


def row_factor_freshness(run: driver.Run, env: Any) -> None:
    """R3 refusal 14: every model's factors are fresh by the decomposition build's own limit."""

    import portfolio_decomposition as decomposition

    spec = _config_path(run, "base_decomposition_spec")
    root = _config_path(run, "base_decomposition_source_root")
    try:
        findings = decomposition.factor_freshness_findings(spec, root)
    except decomposition.DecompositionError as exc:
        raise driver.Refusal(f"decomposition: {exc}") from exc
    if findings:
        raise driver.Refusal(f"factors refused by the build: {findings[:4]}")


def row_public_factor_month(run: driver.Run, env: Any) -> None:
    """The public factor bundle carries the month its publisher owed at THIS cutoff.

    The bundle's own CURRENT state was judged on the day it was captured, so a bundle carried over from the
    previous release still says CURRENT (2026-12-18: September factors, October published 2026-12-08).
    """

    import portfolio_public_decomposition_sources as sources

    for key in ("factors_bundle_id", "requested_as_of"):
        if key not in run.values:
            raise driver.Refusal(f"run config lacks {key!r}")
    cycle = driver.read_json(run.cycle / "resolved-cycle.json")
    bundle = Path(cycle["public_bundles"]["factors"]) / run.values["factors_bundle_id"]
    manifest = bundle / "source-manifest.json"
    if not manifest.is_file():
        raise driver.Refusal(f"public factor bundle {manifest} does not exist")
    owed = sources.required_observation_month_end(
        date.fromisoformat(run.values["requested_as_of"])
    ).strftime("%Y-%m")
    late = [
        f"{row['path']} ends {row['last_date']}"
        for row in driver.read_json(manifest)["outputs"]
        if row["last_date"][:7] < owed
    ]
    if late:
        raise driver.Refusal(f"public factors lack published month {owed}: {late}")


def row_comparison_dates(run: driver.Run, env: Any) -> None:
    """No benchmark or model comparison is cut short because its reference series was not refreshed.

    A comparison that ends before its reference does (an account that closed) is complete.
    """

    if "requested_as_of" not in run.values:
        raise driver.Refusal("run config lacks requested_as_of")
    path = run.cycle / "attribution-spec.json"
    if not path.is_file():
        raise driver.Refusal(f"attribution spec {path} is not written yet")
    spec = driver.read_json(path)
    source = driver.read_json(Path(spec["return_source"]["source_manifest_path"]))
    ends = {row["series_id"]: row["last_date"] for row in source["series"]}
    cutoff = run.values["requested_as_of"]
    late = set()
    for row in (*spec["benchmark_comparisons"], *spec["comparisons"]):
        series, observed = row.get("reference_series_id"), row.get("observed_end")
        if series is None or observed is None:
            continue
        if series not in ends:
            raise driver.Refusal(f"return source lacks {series}")
        if ends[series] < cutoff and observed >= ends[series]:
            late.add(f"{row['strategy_id']}: {series} ends {ends[series]}")
    if late:
        raise driver.Refusal(f"references end before {cutoff}: {sorted(late)}")


ROWS_G1B = (
    ("g1:attribution-contract", row_attribution_contract),
    ("g1:factor-freshness", row_factor_freshness),
    ("g1:public-factor-month", row_public_factor_month),
    ("g1:comparison-dates", row_comparison_dates),
)
