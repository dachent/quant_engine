"""#899: the numeric HWM publishes with a stated bound when every missing point is
bounded away from a new peak, and stays UNAVAILABLE when one could hide a peak.

Same rule in the report (``_hwm_numerical_from_envelope``) and the panel
(``_compute_panel_numerical_hwm``); the numbers come from the governed PORT-HWM-4
proof (the unified source) and the bound from the pinned gap-bounds file.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from decimal import Decimal
from pathlib import Path
import sys
from typing import Any

import pytest

import portfolio_control_panel as panel

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "portfolio_report", REPOSITORY_ROOT / "tools" / "portfolio_report.py"
)
assert SPEC is not None and SPEC.loader is not None
reporter = sys.modules.get("portfolio_report") or importlib.util.module_from_spec(SPEC)
if "portfolio_report" not in sys.modules:
    with pytest.MonkeyPatch.context() as _registry:
        _registry.setitem(sys.modules, "portfolio_report", reporter)
        SPEC.loader.exec_module(reporter)

STRATEGY = "robuxio-crypto"
DAYS = ("2026-01-27", "2026-07-03")


def _receipts() -> list[dict[str, Any]]:
    def span(day: str) -> dict[str, Any]:
        year, month, dom = (int(part) for part in day.split("-"))
        return {
            "end_endpoint_sha256": "b" * 64,
            "missing_source_date": day,
            "return": "-0.01",
            "span_days": 2,
            "span_end_date": f"{year:04d}-{month:02d}-{dom + 1:02d}",
            "span_start_date": f"{year:04d}-{month:02d}-{dom - 1:02d}",
            "start_endpoint_sha256": "c" * 64,
            "subscription_events_in_span": 0,
        }

    return [
        {
            "evidence_layer": "ACCOUNT_LIVE",
            "receipt": {
                "admission_cutoff": "2026-09-03",
                "daily_cumulative_return": "0",
                "daily_return_observations": 2,
                "daily_return_series_schema": "ordered-date-return/1",
                "daily_return_series_sha256": "a" * 64,
                "epoch_cumulative_return": "-0.01",
                "epoch_holding_period_link_observations": 2 + len(DAYS),
                "observed_end": "2026-09-03",
                "observed_start": "2026-01-01",
                "source_gap_policy_sha256": "d" * 64,
                "span_return_receipts": [span(day) for day in DAYS],
            },
            "source_generation_id": "e" * 64,
            "source_id": "matrixport-account-generation",
            "strategy_id": STRATEGY,
        }
    ]


def _bounds(tmp_path: Path, **override: Any) -> Path:
    def point(day: str) -> dict[str, Any]:
        row: dict[str, Any] = {
            "strategy_id": STRATEGY,
            "date": day,
            "origin": "DERIVED_BRIDGE_WITH_CLOSURE",
            "nav": "0.85",
            "range_low": "0.8498",
            "range_high": "0.8502",
            "prior_high": "0.9356",
            "max_observed_closure_error": "0.0366",
            "tolerance_relative": "0.005",
        }
        row.update(override if day == DAYS[1] else {})
        return row

    path = tmp_path / "gap-bounds.json"
    path.write_bytes(
        json.dumps(
            {
                "schema": "portfolio-hwm-gap-bounds/1",
                "points": [point(day) for day in DAYS],
            }
        ).encode("utf-8")
    )
    return path


PROOF: dict[str, Any] = {
    "status": "AVAILABLE",
    "current_index": "112.5",
    "current_drawdown": "-0.04",
    "maximum_drawdown": "-0.10",
    "receipt_sha256": "f" * 64,
    "complete_through": "2026-09-03",
    "index_path": [
        {"as_of": day}
        for day in ("2026-01-26", "2026-01-28", "2026-07-02", "2026-07-04")
    ],
}


def _catalog(**extra: Any) -> dict[str, Any]:
    """A catalog whose envelope passes the (stubbed) contract gates."""

    return {
        "epoch_hpr_receipts": _receipts(),
        "hwm_inputs": {"periods": [{"date": "2026-09-03"}]},
        "hwm_acceptance_record": {},
        "allocations": [],
        "source_artifacts": [],
        "strategy_returns": [],
        "as_of_date": "2026-09-03",
        **extra,
    }


@pytest.fixture(autouse=True)
def _contract_gates_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reporter, "validate_hwm_inputs_envelope", lambda *a, **k: None)
    monkeypatch.setattr(panel, "_validate_panel_hwm_envelope", lambda *a, **k: None)


def _report(tmp_path: Path, proof: Any = PROOF, **override: Any) -> dict[str, Any]:
    return reporter._hwm_numerical_from_envelope(
        _catalog(),
        governed_proof=proof,
        gap_bounds_path=_bounds(tmp_path, **override),
    )


def _panel(tmp_path: Path, proof: Any = PROOF, **override: Any) -> dict[str, Any]:
    return panel._compute_panel_numerical_hwm(
        _catalog(epoch_hpr_receipts=[]),
        _receipts(),
        governed_proof=proof,
        gap_bounds_path=_bounds(tmp_path, **override),
    )


@pytest.mark.parametrize("compute", [_report, _panel])
def test_bounded_gaps_publish_the_governed_numeric_hwm_with_the_bound(
    compute: Any, tmp_path: Path
) -> None:
    result = compute(tmp_path)
    assert result["hwm_numerical_status"] == "AVAILABLE"
    assert result["hwm_index"] == "1.125"
    assert result["hwm_current_drawdown"] == "0.04"
    assert result["hwm_maximum_drawdown"] == "0.1"
    assert result["hwm_numerical_basis"] == (
        "PORT-HWM-4_GOVERNED_WITH_BOUNDED_MISSING_POINTS"
    )
    bound = result["hwm_gap_bound"]
    assert bound["governed_receipt_sha256"] == "f" * 64
    assert (
        bound["input_sha256"]
        == hashlib.sha256((tmp_path / "gap-bounds.json").read_bytes()).hexdigest()
    )
    verdicts = bound["strategies"][STRATEGY]
    assert [item["date"] for item in verdicts] == list(DAYS)
    assert all(item["cannot_hide_peak"] for item in verdicts)
    assert "hwm_numerical_reason" not in result


@pytest.mark.parametrize("compute", [_report, _panel])
def test_a_gap_that_could_hide_a_peak_stays_unavailable(
    compute: Any, tmp_path: Path
) -> None:
    """KILL: one missing point whose bound reaches the prior high blocks the numeric HWM."""

    result = compute(tmp_path, nav="0.9100", range_low="0.9090", range_high="0.9100")
    assert result == {
        "hwm_numerical_status": "UNAVAILABLE",
        "hwm_numerical_reason": "MISSING_DAILY_POINT_CAN_HIDE_PEAK",
    }


@pytest.mark.parametrize("compute", [_report, _panel])
def test_a_missing_point_stays_unavailable(compute: Any, tmp_path: Path) -> None:
    path = _bounds(tmp_path)
    document = json.loads(path.read_bytes())
    document["points"] = document["points"][:1]
    path.write_bytes(json.dumps(document).encode("utf-8"))
    kwargs = {"governed_proof": PROOF, "gap_bounds_path": path}
    if compute is _report:
        result = reporter._hwm_numerical_from_envelope(_catalog(), **kwargs)
    else:
        result = panel._compute_panel_numerical_hwm(
            _catalog(epoch_hpr_receipts=[]), _receipts(), **kwargs
        )
    assert result["hwm_numerical_reason"] == "MISSING_DAILY_POINT_CAN_HIDE_PEAK"


@pytest.mark.parametrize("compute", [_report, _panel])
def test_bounded_gaps_without_a_governed_path_are_unavailable(
    compute: Any, tmp_path: Path
) -> None:
    for proof in (None, {**PROOF, "status": "UNAVAILABLE"}):
        assert compute(tmp_path, proof=proof) == {
            "hwm_numerical_status": "UNAVAILABLE",
            "hwm_numerical_reason": "GOVERNED_PATH_ABSENT_FOR_BOUNDED_GAPS",
        }


def test_report_and_panel_agree(tmp_path: Path) -> None:
    assert _report(tmp_path) == _panel(tmp_path)


def test_the_pinned_repository_bounds_cover_the_declared_matrixport_gaps() -> None:
    """The real governed file bounds exactly the three declared Matrixport gap days."""

    from quant_engine.portfolio_ledger.hwm_gap_bounds import (
        assess_gap_bounds_document,
    )

    path = REPOSITORY_ROOT / "contracts" / "portfolio-hwm-gap-bounds-v1.json"
    document = json.loads(path.read_bytes())
    spans = [
        {"missing_source_date": day}
        for day in ("2026-01-27", "2026-07-03", "2026-10-16")
    ]
    result = assess_gap_bounds_document({STRATEGY: spans}, document, "0" * 64)
    assert result["status"] == "BOUNDED"


@pytest.mark.parametrize(
    ("schema", "path"),
    [
        ("report-data.schema.json", ("properties", "hwm_summary")),
        ("control-panel-data.schema.json", ("properties", "hwm_summary")),
    ],
)
def test_both_closed_schemas_admit_the_bounded_summary_fields(
    schema: str, path: tuple[str, ...]
) -> None:
    node: Any = json.loads(
        (REPOSITORY_ROOT / "schemas" / "portfolio" / schema).read_bytes()
    )
    for key in path:
        node = node[key]
    assert node["additionalProperties"] is False
    assert "hwm_gap_bound" in node["properties"]
    assert "hwm_numerical_basis" in node["properties"]


@pytest.mark.parametrize("compute", [_report, _panel])
def test_a_proof_that_does_not_observe_the_span_endpoints_stays_unavailable(
    compute: Any, tmp_path: Path
) -> None:
    """KILL: the bound speaks for a proof only when its path runs through the endpoints."""

    for path in ([], [{"as_of": "2026-01-26"}, {"as_of": "2026-01-28"}]):
        assert compute(tmp_path, proof={**PROOF, "index_path": path}) == {
            "hwm_numerical_status": "UNAVAILABLE",
            "hwm_numerical_reason": "MISSING_DAILY_POINT_CAN_HIDE_PEAK",
        }


def test_the_envelope_gates_run_before_the_governed_numbers_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KILL (reviewer finding): bounded gaps never bypass the PORT-HWM-3 envelope gates."""

    bounds = _bounds(tmp_path)

    def report(catalog: dict[str, Any]) -> dict[str, Any]:
        return reporter._hwm_numerical_from_envelope(
            catalog, governed_proof=PROOF, gap_bounds_path=bounds
        )

    no_inputs = _catalog()
    del no_inputs["hwm_inputs"]
    assert report(no_inputs)["hwm_numerical_reason"] == "NO_HWM_INPUTS"
    no_context = _catalog()
    del no_context["hwm_acceptance_record"]
    assert report(no_context)["hwm_numerical_reason"] == "MISSING_CONSUMPTION_CONTEXT"

    def refuse(*_a: Any, **_k: Any) -> None:
        raise reporter.HwmInputsContractError("ENDPOINT_NOT_RECONCILED", "x")

    monkeypatch.setattr(reporter, "validate_hwm_inputs_envelope", refuse)
    assert report(_catalog())["hwm_numerical_reason"] == "ENDPOINT_NOT_RECONCILED"
    monkeypatch.undo()

    # panel: an envelope the contract refuses raises, never publishes
    def panel_refuse(*_a: Any, **_k: Any) -> None:
        raise panel.ControlPanelValidationError("envelope refused")

    monkeypatch.setattr(panel, "_validate_panel_hwm_envelope", panel_refuse)
    with pytest.raises(panel.ControlPanelValidationError):
        panel._compute_panel_numerical_hwm(
            _catalog(epoch_hpr_receipts=[]),
            _receipts(),
            governed_proof=PROOF,
            gap_bounds_path=bounds,
        )


@pytest.mark.parametrize("compute", [_report, _panel])
def test_a_governed_proof_older_than_the_envelope_stays_unavailable(
    compute: Any, tmp_path: Path
) -> None:
    result = compute(tmp_path, proof={**PROOF, "complete_through": "2026-08-30"})
    assert result["hwm_numerical_reason"] == "MISSING_DAILY_POINT_CAN_HIDE_PEAK"


def test_the_panel_mirrors_the_report_receipt_rules(tmp_path: Path) -> None:
    """KILL (reviewer finding): duplicate strategy receipts and a subscription inside a span refuse."""

    bounds = _bounds(tmp_path)
    two = _receipts() * 2
    with pytest.raises(panel.ControlPanelValidationError):
        panel._compute_panel_numerical_hwm(
            _catalog(epoch_hpr_receipts=[]),
            two,
            governed_proof=PROOF,
            gap_bounds_path=bounds,
        )
    sub = _receipts()
    sub[0]["receipt"]["span_return_receipts"][0]["subscription_events_in_span"] = 1
    with pytest.raises(panel.ControlPanelValidationError):
        panel._compute_panel_numerical_hwm(
            _catalog(epoch_hpr_receipts=[]),
            sub,
            governed_proof=PROOF,
            gap_bounds_path=bounds,
        )


def _e2_findings(summary: dict[str, Any]) -> list[Any]:
    """Run the validator's completeness check on a report holding only ``summary``."""

    from types import SimpleNamespace

    from acceptance.validate import checks

    ctx = checks.Context(
        gen=SimpleNamespace(report={"hwm_summary": summary}, panel={}),  # type: ignore[arg-type]
        cutoff=__import__("datetime").date(2026, 9, 3),
        cutoff_source="test",
    )
    return [
        f
        for f in checks.check_completeness(ctx)
        if "E2" in f.defect_ids and f.entity == "hwm_summary"
    ]


def test_validator_reachability_the_bounded_summary_clears_e2(tmp_path: Path) -> None:
    """#899/#895 E2: hwm_summary and hwm_governed_proof no longer disagree.

    Builder-class output with every missing point bounded passes the validator's
    numeric-HWM gate; the same output with a gap that could hide a peak is refused.
    """

    assert _e2_findings(_report(tmp_path)) == []
    hidden = _report(tmp_path, range_high="0.95")
    assert hidden["hwm_numerical_status"] == "UNAVAILABLE"
    assert len(_e2_findings(hidden)) == 1


@pytest.mark.parametrize("compute", [_report, _panel])
def test_summary_numbers_are_the_governed_proof_numbers(
    compute: Any, tmp_path: Path
) -> None:
    """The unified summary restates the governed proof (index/100, signed drawdowns)."""

    result = compute(tmp_path)
    assert Decimal(result["hwm_index"]) == Decimal(PROOF["current_index"]) / 100
    assert Decimal(result["hwm_current_drawdown"]) == -Decimal(
        PROOF["current_drawdown"]
    )
    assert Decimal(result["hwm_maximum_drawdown"]) == -Decimal(
        PROOF["maximum_drawdown"]
    )


def test_the_pinned_bounds_name_every_hashed_evidence_input() -> None:
    """#899: the derived days are bound to hashed evidence, not asserted bare."""

    document = json.loads(
        (
            REPOSITORY_ROOT / "contracts" / "portfolio-hwm-gap-bounds-v1.json"
        ).read_bytes()
    )
    evidence = document["evidence_sha256"]
    assert len(evidence) == 5
    assert all(len(v) == 64 and int(v, 16) >= 0 for v in evidence.values())


RECORD_DATES = ("2026-01-27", "2026-07-03", "2026-10-16")


# two epochs: one open, one closed after 2026-01-03 (the kind the old index left out)
_NAVS = {
    "open": ("2026-01-01", ("1000", "1010", "1020", "1030", "1040")),
    "closed": ("2026-01-01", ("1000", "900", "800")),
}


def _epoch_rows() -> list[dict[str, Any]]:
    rows = []
    for name, (first, navs) in _NAVS.items():
        links = [
            {
                "start_date": f"2026-01-0{day}",
                "end_date": f"2026-01-0{day + 1}",
                "base_nav": base,
                "beginning_flow": "0",
                "factor": str(Decimal(end) / Decimal(base)),
            }
            for day, (base, end) in enumerate(zip(navs, navs[1:]), start=1)
        ]
        rows.append(
            {
                "account_id": name,
                "strategy_id": name,
                "effective_start": first,
                "observation_trace": {"links": links},
            }
        )
    return rows


def _accepted_shape_proof(**over: Any) -> dict[str, Any]:
    # the summed values: 2000, 1910, 1820, then the open epoch alone
    index = [Decimal(100), Decimal("95.5"), Decimal(91)]
    index.append(index[-1] * 1030 / 1020)
    index.append(index[-1] * 1040 / 1030)
    peak = worst = Decimal(0)
    path = []
    for day, value in enumerate(index, start=1):
        peak = max(peak, value)
        drawdown = value / peak - 1
        worst = min(worst, drawdown)
        path.append(
            {
                "as_of": f"2026-01-0{day}",
                "index": str(value),
                "hwm": str(peak),
                "drawdown": str(drawdown),
            }
        )
    proof: dict[str, Any] = {
        "policy_id": "PORT-HWM-4",
        "complete_through": path[-1]["as_of"],
        "current_index": path[-1]["index"],
        "current_hwm": path[-1]["hwm"],
        "current_drawdown": path[-1]["drawdown"],
        "maximum_drawdown": str(worst),
        "index_path": path,
    }
    proof.update(over)
    return proof


def test_an_index_that_agrees_with_the_epoch_values_passes_and_anything_else_pends() -> (
    None
):
    from quant_engine.portfolio_ledger import hwm_series_check

    rows = _epoch_rows()
    assert hwm_series_check(_accepted_shape_proof(), rows) == []
    path = _accepted_shape_proof()["index_path"]
    # KILL: a wrongly summarised series is not published
    for over in (
        {"complete_through": "2026-11-09"},
        {"current_index": "160.7000"},
        {"current_hwm": "999"},
        {"maximum_drawdown": "-0.9"},
        {"index_path": []},
        {"index_path": path[1:]},
    ):
        assert hwm_series_check(_accepted_shape_proof(**over), rows), over
    # KILL: an index built without the closed epoch, self-consistent but wrong
    alone = hwm_series_check(_accepted_shape_proof(), rows[:1])
    assert any("differ from the summed epoch values" in r for r in alone)
    assert hwm_series_check(_accepted_shape_proof(), None)


def test_a_failed_check_pends_and_never_raises() -> None:
    from quant_engine.portfolio_ledger import apply_hwm_series_check

    raw = _bounds_bytes()
    passed = apply_hwm_series_check(_accepted_shape_proof(), _epoch_rows(), raw)
    assert passed["financial_acceptance"] == "CHECK_PASSED"
    pending = apply_hwm_series_check(_accepted_shape_proof(), [], raw)
    assert pending["financial_acceptance"] == "CHECK_PENDING"


def test_a_checked_proof_publishes_without_an_envelope(tmp_path: Path) -> None:
    catalog = _catalog()
    del catalog["hwm_inputs"]
    bounds = _bounds(tmp_path)
    passed = {**PROOF, "financial_acceptance": "CHECK_PASSED"}
    result = reporter._hwm_numerical_from_envelope(
        catalog, governed_proof=passed, gap_bounds_path=bounds
    )
    assert result["hwm_numerical_status"] == "AVAILABLE"
    assert Decimal(result["hwm_index"]) == Decimal(PROOF["current_index"]) / 100


@pytest.mark.parametrize("compute", [_report, _panel])
def test_acceptance_does_not_bypass_the_bound_gate(
    compute: Any, tmp_path: Path
) -> None:
    """KILL (review): an accepted proof with an unsafe bound is still UNAVAILABLE."""

    accepted = {**PROOF, "financial_acceptance": "CHECK_PASSED"}
    result = compute(tmp_path, proof=accepted, range_high="0.95")
    assert result["hwm_numerical_status"] == "UNAVAILABLE"


MONEY = {
    "status": "AVAILABLE",
    "basis": "CUMULATIVE_NET_GAIN_USD_NAV_LESS_NET_CONTRIBUTIONS",
    "check_status": "TIED_TO_EPOCH_GAINS",
    "warnings": [],
    "window_start": "2026-01-01",
    "complete_through": "2026-09-03",
    "current_gain_usd": "90.00",
    "hwm_usd": "100.00",
    "hwm_date": "2026-08-01",
    "capital_at_hwm_usd": "1000.00",
    "shortfall_usd": "10.00",
    "shortfall_of_capital_at_hwm": "0.010000",
    "maximum_drawdown_usd": "20.00",
    "maximum_drawdown_date": "2026-08-15",
    "maximum_drawdown_of_capital_at_peak": "0.020000",
}
RECORD_DATES = tuple(
    p["date"] for p in json.loads(reporter.HWM_GAP_BOUNDS.read_bytes())["points"]
)


def _bounds_bytes() -> bytes:
    return reporter.HWM_GAP_BOUNDS.read_bytes()


def _candidate_proof(state: str) -> dict[str, Any]:
    return {
        **PROOF,
        "financial_acceptance": state,
        "policy_id": "PORT-HWM-4",
        "maximum_drawdown": "-0.10",
        "current_hwm": "117.0",
        "evaluated_on": "2026-09-03",
        "return_basis": "AS_HELD",
    }


def _receipts_on(dates: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        {
            "strategy_id": "robuxio-crypto",
            "receipt": {
                "span_return_receipts": [
                    {
                        "missing_source_date": d,
                        "span_start_date": d,
                        "span_end_date": d,
                        "return": "0.01",
                    }
                    for d in dates
                ]
            },
        }
    ]


def test_the_panel_label_counts_the_checked_points_and_a_mismatch_raises() -> None:
    summary = {"policy_id": "PORT-HWM-4"}
    candidate = panel._hwm_candidate(
        _candidate_proof("CHECK_PASSED"), summary, _receipts_on(RECORD_DATES), MONEY
    )
    assert candidate is not None
    assert candidate["status"] == "CHECK_PASSED"
    assert candidate["not_accepted_register"] is None
    assert candidate["label"].endswith("filled by span returns: 3")
    assert candidate["kpi"]["label"] == candidate["label"]
    # KILL: a filled day the reference has no bound for
    for dates in ((*RECORD_DATES, "2026-03-03"), (*RECORD_DATES[:2], "2026-10-17")):
        with pytest.raises(panel.ControlPanelValidationError):
            panel._hwm_candidate(
                _candidate_proof("CHECK_PASSED"), summary, _receipts_on(dates), MONEY
            )
    pending = panel._hwm_candidate(
        _candidate_proof("CHECK_PENDING"),
        summary,
        _receipts_on(RECORD_DATES),
        MONEY,
    )
    assert candidate["current_hwm"] == "100.00"
    assert candidate["current_drawdown"] == "-0.01"
    assert pending is not None
    assert pending["status"] == "CANDIDATE_CHECK_PENDING"
    assert pending["not_accepted_register"] == "E2"


def test_a_filled_day_without_a_bound_is_not_published() -> None:
    """KILL (review): only days the gap contract already bounds may be span-filled."""

    from quant_engine.portfolio_ledger import (
        apply_hwm_series_check,
        receipt_missing_points,
    )

    for dates, state in (
        (RECORD_DATES, "CHECK_PASSED"),
        (RECORD_DATES[:2], "CHECK_PASSED"),
        ((), "CHECK_PASSED"),
        ((*RECORD_DATES, "2026-03-03"), "CHECK_PENDING"),
        ((*RECORD_DATES[:2], "2026-10-17"), "CHECK_PENDING"),
    ):
        out = apply_hwm_series_check(
            _accepted_shape_proof(),
            _epoch_rows(),
            _bounds_bytes(),
            receipt_missing_points(_receipts_on(dates)),
        )
        assert out["financial_acceptance"] == state, dates


def test_an_accepted_candidate_states_no_unaccepted_reason() -> None:
    candidate = panel._hwm_candidate(
        _candidate_proof("CHECK_PASSED"),
        {
            "policy_id": "PORT-HWM-3",
            "hwm_numerical_status": "UNAVAILABLE",
            "hwm_numerical_reason": "NO_HWM_INPUTS",
        },
        _receipts_on(RECORD_DATES),
        MONEY,
    )
    assert candidate is not None
    assert candidate["not_accepted_reason"] is None
