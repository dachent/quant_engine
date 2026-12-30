"""A6, B1 and B3: named acceptance tests over the real smoke9 shapes.

The ledger rows were UNVERIFIED: the validator output names a check only when it fires,
so on a clean generation silence proved nothing about whether the check ran over the
entity.  Each test below runs the real check (or the real expected-row path) over rows
copied verbatim from the smoke9 report (``rows/smoke9_real_rows.json``), asserts
the preconditions that make the comparison happen (so a green result is a positive
record, not an absence), and pairs it with a bad control that must fire.

* A6  Volatis 2025-11-13: a deposit lands on a day the account falls 6.18 percent.  The
  published daily return is the capital identity of the day (next beginning capital over
  this beginning capital, the deposit being inside the beginning capital), not the
  deposit read as a gain.
* B1  flow_count against the capital-flow legs: volatis 11, grizzly 0, qsi 0.
* B3  the account return inside a benchmark comparison equals the compounded live
  series (volatis and p123-eu), recomputed here from the fixture rows.
"""

from __future__ import annotations

import copy
from decimal import Decimal, localcontext
import json
from pathlib import Path
from typing import Any

from test_validate_generation import CUTOFF, Spec, build

from acceptance.validate import checks
from acceptance.validate.generation import load_generation

FIXTURE = Path(__file__).parent / "rows" / "smoke9_real_rows.json"
VOLATIS = "volatis-strategy"
P123_EU = "p123-eu"


def _real() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="ascii"))


def _context(gen_dir: Path, expected: list[dict[str, Any]] | None = None) -> Any:
    context = checks.Context(
        gen=load_generation(gen_dir),
        cutoff=checks.to_date(CUTOFF) or checks.date.today(),
        cutoff_source="test",
    )
    context.repo_root = gen_dir.parent / "test-authority"
    return context


# ------------------------------------------------------------------------------ B1


def _flow_world(tmp_path: Path, patch: Any = None) -> checks.Context:
    real = _real()
    twr = copy.deepcopy(real["flow_twr_mwr"])
    manifest = copy.deepcopy(real["flow_manifest"])
    if patch is not None:
        patch(twr, manifest)

    def report(document: dict[str, Any]) -> None:
        document["twr_mwr"] = twr

    def panel(document: dict[str, Any]) -> None:
        document["account_manifest"]["rows"] = manifest

    return _context(build(tmp_path / "gen", Spec(report=[report], panel=[panel])))


def _flow_counts(context: checks.Context) -> dict[str, list[tuple[Any, int]]]:
    """Per strategy: each epoch's published flow_count and its matched trace length."""

    found: dict[str, list[tuple[Any, int]]] = {}
    for _, row in checks.twr_rows(context):
        matched = checks.manifest_match(context, row)
        assert matched is not None, row["account_id"]
        found.setdefault(row["strategy_id"], []).append(
            (row["flow_count"], len(matched[1]["capital_flow_trace"]))
        )
    return found


def test_b1_the_real_flow_counts_equal_their_legs_and_the_check_runs(
    tmp_path: Path,
) -> None:
    """volatis 11, grizzly 0, qsi 0 (two epochs): each row matched, each compared."""

    context = _flow_world(tmp_path)
    assert _flow_counts(context) == {
        "volatis-strategy": [(11, 11)],
        "grizzlybears-vtma": [(0, 0)],
        "qsi": [(0, 0), (0, 0)],
    }
    volatis = next(
        row for _, row in checks.twr_rows(context) if row["strategy_id"] == VOLATIS
    )
    matched = checks.manifest_match(context, volatis)
    assert matched is not None
    # the MWR leg of the check is reached: two or more cash flows and a net capital
    assert len(volatis["mwr_cashflows"]) >= 2
    assert checks.to_decimal(matched[1]["net_capital"]) is not None
    assert checks.to_decimal(matched[1]["performance_opening_value"]) is not None
    assert list(checks.check_flow_lists(context)) == []


def _drop_a_volatis_leg(
    twr: list[dict[str, Any]], manifest: list[dict[str, Any]]
) -> None:
    for row in manifest:
        if row["strategy_id"] == VOLATIS:
            row["capital_flow_trace"].pop()


def test_b1_a_flow_count_that_is_not_its_legs_is_a_blocker(tmp_path: Path) -> None:
    """Bad control: ten legs against the published count of eleven."""

    context = _flow_world(tmp_path, _drop_a_volatis_leg)
    findings = list(checks.check_flow_lists(context))
    assert [(f.check_id, f.klass, f.defect_ids) for f in findings] == [
        ("returns.flow_lists_agree", checks.BLOCKER_INVARIANT, ("B1",))
    ]
    assert findings[0].observed == {"twr_flow_count": 11}
    assert findings[0].expected == {"capital_flow_trace_events": 10}


def _add_a_grizzly_leg(
    twr: list[dict[str, Any]], manifest: list[dict[str, Any]]
) -> None:
    for row in manifest:
        if row["strategy_id"] == "grizzlybears-vtma":
            row["capital_flow_trace"].append(
                {"amount": "1", "class": "DEPOSIT", "event_date": "2026-03-02"}
            )


def test_b1_a_leg_the_published_zero_count_does_not_know_is_a_blocker(
    tmp_path: Path,
) -> None:
    context = _flow_world(tmp_path, _add_a_grizzly_leg)
    findings = list(checks.check_flow_lists(context))
    assert [(f.klass, f.observed, f.expected) for f in findings] == [
        (
            checks.BLOCKER_INVARIANT,
            {"twr_flow_count": 0},
            {"capital_flow_trace_events": 1},
        )
    ]


def _skew_an_interior_mwr_flow(
    twr: list[dict[str, Any]], manifest: list[dict[str, Any]]
) -> None:
    for row in twr:
        if row["strategy_id"] == VOLATIS:
            interior = row["mwr_cashflows"][1]
            interior["amount"] = str(Decimal(interior["amount"]) - 5)


def test_b1_mwr_flows_that_do_not_sum_to_the_net_capital_are_a_blocker(
    tmp_path: Path,
) -> None:
    context = _flow_world(tmp_path, _skew_an_interior_mwr_flow)
    findings = list(checks.check_flow_lists(context))
    assert [(f.check_id, f.klass) for f in findings] == [
        ("returns.flow_lists_agree", checks.BLOCKER_INVARIANT)
    ]
    assert findings[0].pointer.endswith(".mwr_cashflows")


# ------------------------------------------------------------------------------ B3


def _compounded_from_fixture(strategy: str) -> Decimal:
    """The window compound, recomputed from the fixture rows with plain Decimal."""

    real = _real()
    metrics = real["benchmark_comparisons"][strategy]["metrics"]
    total = Decimal(1)
    with localcontext() as ctx:
        ctx.prec = 40
        for row in real["strategy_returns"][strategy]:
            if (
                row["evidence_layer"] == "ACCOUNT_LIVE"
                and metrics["observed_start"] <= row["date"] <= metrics["observed_end"]
            ):
                total *= 1 + Decimal(row["return"])
    return total - 1


def _benchmark_world(tmp_path: Path, patch: Any = None) -> checks.Context:
    real = _real()
    returns = copy.deepcopy(real["strategy_returns"])
    comparisons = copy.deepcopy(real["benchmark_comparisons"])
    summary = copy.deepcopy(real["strategy_summary"])
    if patch is not None:
        patch(returns, comparisons, summary)

    def report(document: dict[str, Any]) -> None:
        for rows in returns.values():
            document["strategy_returns"].extend(rows)
        for row in summary.values():
            # a base row carries the fields the panel derivation needs
            shell = copy.deepcopy(document["strategy_summary"][0])
            shell.update(row)
            shell["strategy_name"] = row["strategy_id"]
            document["strategy_summary"].append(shell)
        document["strategy_attribution"] = {
            "benchmark_comparisons": list(comparisons.values())
        }

    return _context(build(tmp_path / "gen", Spec(report=[report])))


def _window(context: checks.Context, strategy: str) -> tuple[Decimal, Decimal, int]:
    row = next(
        item
        for item in checks.node(
            context.report, "strategy_attribution", "benchmark_comparisons"
        )
        if item["strategy_id"] == strategy
    )
    metrics = row["metrics"]
    computed, count = checks.compound_window(
        context,
        strategy,
        checks.to_date(metrics["observed_start"]),
        checks.to_date(metrics["observed_end"]),
    )
    assert computed is not None
    return Decimal(metrics["account_cumulative_return"]), computed, count


def test_b3_the_benchmark_account_return_is_the_live_series_value(
    tmp_path: Path,
) -> None:
    """The shown account returns are the compounded live series (recomputed here)."""

    context = _benchmark_world(tmp_path)
    for strategy in (VOLATIS, P123_EU):
        shown, computed, count = _window(context, strategy)
        assert count > 0, strategy
        value = _compounded_from_fixture(strategy)
        assert abs(shown - value) < Decimal("1e-12"), strategy
        assert abs(computed - value) < Decimal("1e-12"), strategy
        assert abs(shown - computed) <= checks.RETURN_TOLERANCE, strategy
        displayed = next(
            row
            for row in checks.rows(context.report, "strategy_summary")
            if row["strategy_id"] == strategy
        )["benchmark_account_cumulative_return"]
        assert Decimal(displayed) == shown, strategy
    assert list(checks.check_benchmark_account_return(context)) == []


def _perturb_shown(
    returns: dict[str, Any], comparisons: dict[str, Any], summary: dict[str, Any]
) -> None:
    metrics = comparisons[VOLATIS]["metrics"]
    metrics["account_cumulative_return"] = str(
        Decimal(metrics["account_cumulative_return"]) + Decimal("0.001")
    )
    summary[VOLATIS]["benchmark_account_cumulative_return"] = metrics[
        "account_cumulative_return"
    ]


def test_b3_a_benchmark_account_return_off_the_live_series_is_a_blocker(
    tmp_path: Path,
) -> None:
    """Bad control: the comparison is 0.001 above what the live series compounds to."""

    context = _benchmark_world(tmp_path, _perturb_shown)
    findings = list(checks.check_benchmark_account_return(context))
    assert [(f.check_id, f.klass, f.entity, f.defect_ids) for f in findings] == [
        (
            "returns.benchmark_account_return",
            checks.BLOCKER_INVARIANT,
            VOLATIS,
            ("B3",),
        )
    ]
    gap = Decimal(findings[0].message.rsplit(" by ", 1)[1])
    assert abs(gap - Decimal("0.001")) < Decimal("1e-20")


def _drop_a_live_day(
    returns: dict[str, Any], comparisons: dict[str, Any], summary: dict[str, Any]
) -> None:
    returns[P123_EU][:] = [
        row for row in returns[P123_EU] if Decimal(row["return"]) != 0
    ][1:]


def test_b3_a_live_series_missing_a_day_no_longer_reproduces_the_return(
    tmp_path: Path,
) -> None:
    context = _benchmark_world(tmp_path, _drop_a_live_day)
    assert [
        (f.klass, f.entity) for f in checks.check_benchmark_account_return(context)
    ] == [(checks.BLOCKER_INVARIANT, P123_EU)]


def _displayed_differs(
    returns: dict[str, Any], comparisons: dict[str, Any], summary: dict[str, Any]
) -> None:
    summary[P123_EU]["benchmark_account_cumulative_return"] = "0.25"


def test_b3_a_displayed_value_that_is_not_the_comparison_is_a_blocker(
    tmp_path: Path,
) -> None:
    context = _benchmark_world(tmp_path, _displayed_differs)
    findings = list(checks.check_benchmark_account_return(context))
    assert [(f.klass, f.entity, f.message) for f in findings] == [
        (
            checks.BLOCKER_INVARIANT,
            P123_EU,
            "displayed benchmark account return differs from the comparison",
        )
    ]


# ------------------------------------------------------------------------------ A6
