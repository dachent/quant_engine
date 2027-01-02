"""Every fitted regression is shown; a flagged one never feeds a headline or a roll-up."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import portfolio_control_panel as panel
import pytest
import portfolio_orthogonal_risk as risk

from test_orthogonal_risk import _series_row


def _fit(source_key: str, **extra: object) -> dict[str, object]:
    return {"series_id": "A", "source_key": source_key, "status": "AVAILABLE", **extra}


def test_another_markets_fit_is_never_the_strategys_summary_row() -> None:
    lens = {
        "lens_id": "ECONOMIC_FACTOR",
        "default_source_key": "us",
        "series": [_fit("us", out_of_market=True), _fit("europe")],
    }
    chosen = panel._factor_row_for_strategy(
        {"modes": {"LIVE_ONLY": [lens]}}, "LIVE_ONLY", "A"
    )
    assert chosen is not None and chosen["source_key"] == "europe"


def test_flagged_alphas_are_kept_but_are_not_headlines() -> None:
    alpha = {"net_annualized": "0.1", "annualized_standard_error": "0.01"}
    for extra, status in (
        ({"out_of_market": True}, "NOT_A_HEADLINE_OTHER_MARKET"),
        (
            {"alpha": {**alpha, "net_status": "DIAGNOSTIC_ONLY_SIMULATED_RETURNS"}},
            "NOT_A_HEADLINE_SIMULATED_RETURNS",
        ),
    ):
        row = {"status": "AVAILABLE", "alpha": alpha, **extra}
        assert panel._alpha_context(row)["headline_status"] == status
    failed = {"status": "DIAGNOSTIC_ONLY", "diagnostic_detail": {"alpha": alpha}}
    assert panel._fitted_net_alpha(failed) == "0.1"


def test_a_failed_fit_is_orthogonalized_but_left_out_of_the_roll_up() -> None:
    good = _series_row("A")
    failed = deepcopy(_series_row("B"))
    failed["status"] = "DIAGNOSTIC_ONLY"
    failed["diagnostic_detail"] = {
        "alpha": failed["alpha"],
        "orthogonal_attribution": failed["orthogonal_attribution"],
    }
    failed["orthogonal_attribution"] = {"status": "WITHHELD_MODEL_QUALITY_GATE"}
    data = {
        "decomposition_lenses": {
            "modes": {
                # a lens without surfaces is covered too
                "LIVE_ONLY": [{"lens_id": "L", "series": [good, failed]}],
            }
        },
        "strategies": [
            {"strategy_name": name, "strategy_id": name} for name in ("A", "B")
        ],
    }
    block = risk.build_orthogonal_risk_attribution(data)
    cells = {c["series_id"]: c for c in block["modes"]["LIVE_ONLY"]["cells"]}
    assert cells["B"]["status"] == "AVAILABLE"
    assert cells["B"]["flags"] == ["MODEL_FAILED_HOLDOUT_TEST"]
    assert cells["B"]["fit"]["alpha"]["net"] == 0.1
    (aggregate,) = block["modes"]["LIVE_ONLY"]["aggregates"]
    assert "B" not in aggregate.get("included_series", [])
    assert {"series_id": "B", "reason": "MODEL_FAILED_HOLDOUT_TEST"} in aggregate[
        "excluded_series"
    ]
    risk.verify_orthogonal_risk_attribution(block, data)


def test_alpha_ranges_match_hac_repeat_exactly_and_refuse_short_samples() -> None:
    import numpy as np
    import portfolio_alpha_range as ranges
    import portfolio_decomposition as decomposition

    generator = np.random.default_rng(7)
    x = generator.normal(0.0, 0.01, (120, 2))
    y = 0.001 + x @ np.array([0.4, 0.6]) + generator.normal(0.0, 0.005, 120)
    fit = decomposition._fit(x, y, constraint="UNCONSTRAINED", ridge=0.0)
    got = decomposition._static_alpha_range(x, y, fit, 0.0, "UNCONSTRAINED", 252)
    design = np.column_stack((np.ones(120), x))
    error = decomposition._newey_west_standard_errors(
        design, y - design @ np.r_[fit.intercept, fit.exposures], 4
    )[0]
    assert float(got["high_offset"]) == pytest.approx(
        (1.96 + 2.4 / 117) * error * 252, rel=1e-6
    )

    long_only = decomposition._fit(x, y, constraint="LONG_ONLY_SUM_TO_ONE", ridge=0.0)
    drawn = [
        decomposition._static_alpha_range(
            x, y, long_only, 0.0, "LONG_ONLY_SUM_TO_ONE", 252
        )
        for _ in range(2)
    ]
    assert drawn[0] == drawn[1]
    assert float(drawn[0]["low_offset"]) < 0 < float(drawn[0]["high_offset"])

    smooth = decomposition._dynamic_fit(x, y, smoothness=100.0, ridge=1e-10)
    assert (
        decomposition._dynamic_alpha_range(x, y, smooth, 100.0, 1e-10, 252)["status"]
        == "AVAILABLE"
    )
    rough = decomposition._dynamic_fit(x, y, smoothness=1e-8, ridge=1e-10)
    assert decomposition._dynamic_alpha_range(x, y, rough, 1e-8, 1e-10, 252)[
        "status"
    ].startswith("UNAVAILABLE")
    assert (
        ranges.single_factor_range(y[:10], x[:10, 0], 252)["status"]
        == "UNAVAILABLE_TOO_FEW_OBSERVATIONS"
    )


def test_the_batched_long_only_solver_matches_the_fit() -> None:
    import numpy as np
    import portfolio_decomposition as decomposition

    generator = np.random.default_rng(11)
    x = generator.normal(0.0, 0.01, (90, 3))
    series = np.stack(
        [
            x @ np.array(w) + generator.normal(0.0, 0.004, 90)
            for w in ([0.2, 0.3, 0.5], [1.0, 0.0, 0.0])
        ]
    )
    got = decomposition._simplex_intercepts(x, series, 0.0)
    for row, intercept in zip(series, got, strict=True):
        one = decomposition._fit(x, row, constraint="LONG_ONLY_SUM_TO_ONE", ridge=0.0)
        assert intercept == pytest.approx(one.intercept, abs=1e-8)


def test_every_cell_flag_is_admitted_by_the_panel_schema() -> None:
    schema = json.loads(
        (
            Path(__file__).parents[2]
            / "schemas/portfolio/control-panel-data.schema.json"
        ).read_text("utf-8")
    )
    allowed = schema["$defs"]["orthorisk_cell_available"]["properties"]["flags"]
    flags = risk._flags({"status": "DIAGNOSTIC_ONLY", "out_of_market": True})
    assert len(flags) == 2 and set(flags) <= set(allowed["items"]["enum"])
