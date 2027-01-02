"""E2: an unavailable hwm_summary clears only behind a governed proof that passes its check.

Kill cases: passing + valid clears; a restatement, a wrong high-water mark, a missing
bound or an unsafe bound each leave E2 firing.  Synthetic numbers only.
"""

from __future__ import annotations

import copy
import hashlib
from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

import pytest

from acceptance.validate import checks
from acceptance.validate.generation import load_generation
from acceptance.validate.hwm_acceptance import verify_acceptance

from test_validate_generation import CUTOFF, build

# 2026-01-27 is the span-filled missing day
VALUES = [
    ("2026-01-23", "100"),
    ("2026-01-26", "101"),
    ("2026-01-27", "100.5"),
    ("2026-01-28", "100"),
]
PIN = "a" * 64
MISSING = [{"date": "2026-01-27", "strategy_id": "alpha"}]


def _path() -> list[dict[str, str]]:
    peak, out = Decimal(0), []
    for day, value in VALUES:
        peak = max(peak, Decimal(value))
        drawdown = Decimal(value) / peak - 1
        out.append(
            {"as_of": day, "index": value, "hwm": str(peak), "drawdown": str(drawdown)}
        )
    return out


def proof(**over: Any) -> dict[str, Any]:
    path = _path()
    return {
        "status": "AVAILABLE",
        "financial_acceptance": "CHECK_PASSED",
        "policy_id": "PORT-HWM-4",
        "complete_through": "2026-01-28",
        "current_index": "100",
        "current_hwm": "101",
        "current_drawdown": path[-1]["drawdown"],
        "maximum_drawdown": path[-1]["drawdown"],
        "index_path": path,
        "accepted_series_sha256": PIN,
        **over,
    }


def record(**over: Any) -> dict[str, Any]:
    return {
        "schema": "portfolio-hwm-accepted-series/1",
        "policy_id": "PORT-HWM-4",
        "tolerance_relative": "0.000001",
        "missing_daily_points": copy.deepcopy(MISSING),
        "points": [[day, value] for day, value in VALUES[:3]],
        **over,
    }


def bounds(**point_over: Any) -> dict[str, Any]:
    point = {
        "date": "2026-01-27",
        "strategy_id": "alpha",
        "origin": "ADMITTED_ALTERNATE_SOURCE",
        "nav": "0.85",
        "range_low": "0.85",
        "range_high": "0.85",
        "prior_high": "0.90",
        "max_observed_closure_error": "0.036",
        "tolerance_relative": "0.005",
        **point_over,
    }
    return {"points": [point]}


def reasons(**over: Any) -> list[str]:
    args = {
        "proof": proof(),
        "panel_missing": copy.deepcopy(MISSING),
        "record": record(),
        "bounds": bounds(),
        "pin": PIN,
        **over,
    }
    return verify_acceptance(
        args["proof"],
        args["panel_missing"],
        args["record"],
        args["bounds"],
        args["pin"],
    )


def test_accepted_and_valid_clears():
    assert reasons() == []


def _with(row: int, **over: str) -> list[dict[str, str]]:
    path = _path()
    path[row].update(over)
    return path


@pytest.mark.parametrize(
    "over",
    [
        {"proof": None},
        {"proof": proof(status="UNAVAILABLE")},
        {"proof": proof(financial_acceptance="CHECK_PENDING")},
        {"record": None},
        {"record": record(schema="x/1")},
        {"record": record(policy_id="PORT-HWM-3")},
        {"record": record(points=[["2026-01-23", "100.01"]])},  # restated
        {"record": record(points=[["2026-01-22", "100"]])},  # day dropped
        {"record": record(points=[])},
        {"record": record(missing_daily_points=[])},  # a filled day with no bound
        {"pin": "b" * 64},  # not the reference the proof pins
        {"proof": proof(accepted_series_sha256=None)},
        {"proof": proof(index_path=_with(2, hwm="100.5"))},
        {"proof": proof(index_path=_with(2, drawdown="0"))},
        {"proof": proof(current_hwm="101.5")},
        {"proof": proof(maximum_drawdown="-0.5")},
        {"proof": proof(complete_through="2026-01-29")},
    ],
)
def test_each_failed_check_leaves_e2_firing(over):
    assert reasons(**over)


@pytest.mark.parametrize(
    "point",
    [
        {"origin": "SELF_DECLARED"},  # origin not admitted
        {"range_high": "0.89"},  # 0.89 x 1.036 reaches 0.922 > prior high 0.90
        {
            "max_observed_closure_error": "0.20"
        },  # closure wide enough to reach the prior high
        {"prior_high": "0.85"},  # bound reaches the prior high
        {"nav": "0.80"},  # nav below the stated range
        {"tolerance_relative": "-1"},
        {"range_high": "not-a-number"},
    ],
    ids=lambda p: next(iter(p)),
)
def test_an_unsafe_or_malformed_gap_bound_leaves_e2_firing(point):
    assert reasons(bounds=bounds(**point))


def test_the_safe_boundary_is_strict():
    # upper = range_high x (1 + max(closure, tolerance)) = 0.85 x 1.036 = 0.8806 exactly
    safe = bounds(range_high="0.85", nav="0.85", prior_high="0.88061")
    edge = bounds(range_high="0.85", nav="0.85", prior_high="0.8806")
    assert reasons(bounds=safe) == []
    assert reasons(bounds=edge)  # reaching the prior high is unsafe


def test_a_duplicated_or_absent_bound_leaves_e2_firing():
    one = bounds()["points"][0]
    assert reasons(bounds={"points": [one, copy.deepcopy(one)]})
    assert reasons(bounds={"points": []})


# ---------------------------------------------------------------- the check itself


def _context(tmp_path: Path, *, accepted: bool, rec: Any = None, bnd: Any = None):
    gen_dir = build(tmp_path / "g")
    root = tmp_path / "authority"
    contracts = root / "contracts"
    contracts.mkdir(parents=True, exist_ok=True)
    if rec is not False:
        (contracts / "portfolio-hwm-accepted-series-v1.json").write_text(
            json.dumps(rec if rec is not None else record())
        )
    (contracts / "portfolio-hwm-gap-bounds-v1.json").write_text(
        json.dumps(bnd if bnd is not None else bounds())
    )
    ctx = checks.Context(
        gen=load_generation(gen_dir),
        cutoff=checks.to_date(CUTOFF) or date.today(),
        cutoff_source="test",
        repo_root=root,
    )
    ctx.report["hwm_summary"] = {
        "hwm_numerical_status": "UNAVAILABLE",
        "hwm_numerical_reason": "NO_HWM_INPUTS",
    }
    ctx.panel["hwm_governed_proof"] = proof(
        financial_acceptance="CHECK_PASSED" if accepted else "CHECK_PENDING",
        accepted_series_sha256=(
            hashlib.sha256(
                (
                    root / "contracts" / "portfolio-hwm-accepted-series-v1.json"
                ).read_bytes()
            ).hexdigest()
            if rec is not False
            else PIN
        ),
    )
    ctx.panel["advisory"] = {
        "hwm_candidate": {"kpi": {"missing_daily_points": copy.deepcopy(MISSING)}}
    }
    return ctx


def _e2(ctx) -> list[checks.Finding]:
    return [f for f in checks.check_completeness(ctx) if "E2" in f.defect_ids]


def test_the_check_clears_e2_for_an_accepted_matching_proof(tmp_path):
    assert _e2(_context(tmp_path, accepted=True)) == []


def test_the_check_still_fires_without_acceptance(tmp_path):
    found = _e2(_context(tmp_path, accepted=False))
    assert len(found) == 1 and found[0].klass == checks.NOT_READY


def test_the_check_fires_when_the_record_is_absent_or_mismatched(tmp_path):
    assert len(_e2(_context(tmp_path / "a", accepted=True, rec=False))) == 1
    rec = record(points=[["2026-01-23", "99"]])
    found = _e2(_context(tmp_path / "b", accepted=True, rec=rec))
    assert len(found) == 1
    assert found[0].observed["series_check_failures"]


def test_the_check_fires_for_an_unsafe_bound(tmp_path):
    found = _e2(_context(tmp_path, accepted=True, bnd=bounds(prior_high="0.85")))
    assert len(found) == 1
