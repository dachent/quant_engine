"""Can a missing daily NAV point hide a new high-water mark? (#899)

A vendor NAV series can omit a day.  The governed returns path keeps that day as a
two-day holding-period span and never invents a daily point, so a path-dependent
high-water mark cannot see what the span hides.  The span hides nothing when the
missing day's value is *bounded* and the whole bound sits below the prior high:

* the point comes from an admitted origin (an independent alternate source, or a
  bridge derived from neighbouring days with a measured closure error);
* its stated range contains its value, and its uncertainty is the larger of the
  range and the measured error, applied multiplicatively;
* the upper end of that uncertainty is strictly below the prior high.

Anything else (no point, an origin that is not admitted, a malformed field, or a
bound that reaches the prior high) leaves the missing day able to hide a peak, and
the numeric HWM stays UNAVAILABLE.  The function is pure and derives every verdict
from the point's own fields; it never trusts a stated ``cannot_create_new_high``.
"""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, Mapping, Sequence

from .models import decimal_text
from .returns import ValuePeriod, on_common_grid, summed_value_composite

#: Origins a missing point may carry and still count as bounded.
ADMITTED_POINT_ORIGINS: Final = frozenset(
    {"ADMITTED_ALTERNATE_SOURCE", "DERIVED_BRIDGE_WITH_CLOSURE"}
)

_REQUIRED_FIELDS: Final = (
    "date",
    "origin",
    "nav",
    "range_low",
    "range_high",
    "prior_high",
    "max_observed_closure_error",
)


def _decimal(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        parsed = Decimal(str(value))
    except InvalidOperation:
        return None
    return parsed if parsed.is_finite() else None


def _assess_point(point: Mapping[str, Any]) -> dict[str, Any]:
    day = str(point.get("date"))
    verdict: dict[str, Any] = {"date": day, "origin": point.get("origin")}
    if point.get("origin") not in ADMITTED_POINT_ORIGINS:
        return {**verdict, "cannot_hide_peak": False, "reason": "ORIGIN_NOT_ADMITTED"}
    values = {name: _decimal(point.get(name)) for name in _REQUIRED_FIELDS[2:]}
    if any(value is None for value in values.values()):
        return {**verdict, "cannot_hide_peak": False, "reason": "FIELD_INVALID"}
    nav = values["nav"]
    low = values["range_low"]
    high = values["range_high"]
    prior_high = values["prior_high"]
    closure = values["max_observed_closure_error"]
    assert nav is not None and low is not None and high is not None
    assert prior_high is not None and closure is not None
    if not (0 < low <= nav <= high) or prior_high <= 0 or closure < 0:
        return {**verdict, "cannot_hide_peak": False, "reason": "FIELD_INVALID"}
    tolerance: Decimal | None = None
    if point.get("tolerance_relative") is not None:
        tolerance = _decimal(point.get("tolerance_relative"))
        if tolerance is None or tolerance < 0:
            return {**verdict, "cannot_hide_peak": False, "reason": "FIELD_INVALID"}
    # An alternate source is exact to its stated tolerance; a derived bridge is only
    # as good as its worst measured closure.  Take the larger so neither understates.
    bound = max(closure, tolerance) if tolerance is not None else closure
    # The safety comparison is exact (rationals), so ambient Decimal precision can
    # never turn an unsafe point into a bounded one.
    exact_upper = Fraction(high) * (1 + Fraction(bound))
    exact_prior = Fraction(prior_high)
    with localcontext() as ctx:
        ctx.prec = 34
        ctx.rounding = ROUND_HALF_EVEN
        upper = Decimal(exact_upper.numerator) / Decimal(exact_upper.denominator)
        margin = (
            Decimal((exact_prior - exact_upper).numerator)
            / Decimal((exact_prior - exact_upper).denominator)
            / prior_high
        )
        verdict.update(
            {
                "bound_relative": format(bound, "f"),
                "upper_bound_nav": format(upper, "f"),
                "prior_high": format(prior_high, "f"),
                "margin_relative": format(margin, "f"),
            }
        )
    if exact_upper >= exact_prior:
        return {
            **verdict,
            "cannot_hide_peak": False,
            "reason": "BOUND_REACHES_PRIOR_HIGH",
        }
    return {**verdict, "cannot_hide_peak": True, "reason": None}


def assess_missing_point_bounds(
    span_receipts: Sequence[Mapping[str, Any]],
    points: Sequence[Mapping[str, Any]] | None,
) -> dict[str, Any]:
    """Return ``{"status": "BOUNDED"|"UNBOUNDED", "points": [...]}``.

    ``span_receipts`` are the holding-period spans (each names its
    ``missing_source_date``); ``points`` the bounded values for those days.  BOUNDED
    only when there is at least one span and every span has exactly one point that
    cannot hide a peak.  A point for a day no span names is itself unbounded evidence
    (unreconciled), and so is a day named twice.
    """

    declared = [str(span.get("missing_source_date")) for span in span_receipts]
    supplied = list(points or ())
    by_date: dict[str, list[Mapping[str, Any]]] = {}
    for point in supplied:
        by_date.setdefault(str(point.get("date")), []).append(point)
    verdicts: list[dict[str, Any]] = []
    for day in sorted(set(declared)):
        candidates = by_date.get(day, [])
        if len(candidates) != 1:
            verdicts.append(
                {
                    "date": day,
                    "origin": None,
                    "cannot_hide_peak": False,
                    "reason": "NO_POINT" if not candidates else "POINT_DUPLICATED",
                }
            )
        else:
            verdicts.append(_assess_point(candidates[0]))
    for day in sorted(set(by_date) - set(declared)):
        verdicts.append(
            {
                "date": day,
                "origin": None,
                "cannot_hide_peak": False,
                "reason": "POINT_WITHOUT_SPAN",
            }
        )
    if len(declared) != len(set(declared)):
        verdicts.append(
            {
                "date": None,
                "origin": None,
                "cannot_hide_peak": False,
                "reason": "SPAN_DUPLICATED",
            }
        )
    bounded = bool(declared) and all(item["cannot_hide_peak"] for item in verdicts)
    return {"status": "BOUNDED" if bounded else "UNBOUNDED", "points": verdicts}


GAP_BOUNDS_SCHEMA: Final = "portfolio-hwm-gap-bounds/1"
GOVERNED_BASIS: Final = "PORT-HWM-4_GOVERNED_WITH_BOUNDED_MISSING_POINTS"


def assess_gap_bounds_document(
    spans_by_strategy: Mapping[str, Sequence[Mapping[str, Any]]],
    document: Mapping[str, Any],
    input_sha256: str,
) -> dict[str, Any]:
    """Assess each strategy's spans against the pinned bounds document."""

    if document.get("schema") != GAP_BOUNDS_SCHEMA:
        raise ValueError("HWM gap bounds schema is unsupported")
    points = document.get("points")
    if not isinstance(points, list) or not all(isinstance(p, Mapping) for p in points):
        raise ValueError("HWM gap bounds points differ")
    results: dict[str, Any] = {}
    bounded = True
    for strategy_id, spans in sorted(spans_by_strategy.items()):
        if not spans:
            continue
        outcome = assess_missing_point_bounds(
            spans, [p for p in points if p.get("strategy_id") == strategy_id]
        )
        bounded = bounded and outcome["status"] == "BOUNDED"
        results[strategy_id] = outcome["points"]
    return {
        "status": "BOUNDED" if bounded and results else "UNBOUNDED",
        "input_sha256": input_sha256,
        "strategies": results,
    }


def proof_covers_spans(
    proof: Mapping[str, Any],
    spans_by_strategy: Mapping[str, Sequence[Mapping[str, Any]]],
) -> bool:
    """The verified proof's path observes both endpoints of every span.

    The bound says the missing day sits below the prior high; it speaks for this
    proof only when the proof's own path runs through the span's endpoints.
    """

    path = proof.get("index_path")
    if not isinstance(path, Sequence) or isinstance(path, (str, bytes)) or not path:
        return False
    observed = {str(row.get("as_of")) for row in path if isinstance(row, Mapping)}
    return all(
        str(span.get("span_start_date")) in observed
        and str(span.get("span_end_date")) in observed
        for spans in spans_by_strategy.values()
        for span in spans
    )


CHECK_PASSED: Final = "CHECK_PASSED"
CHECK_PENDING: Final = "CHECK_PENDING"
# The index (per strategy sleeve, beginning-capital weighted) against the summed value
# of every epoch: two routes to one path.  They differ by weighting across unvalued
# days only (0.32% at most on the 2026-12-24 data); an index that leaves a funded
# epoch out differs by far more.
INDEX_AGREEMENT_TOLERANCE: Final = Decimal("0.01")


_SAME = Decimal("1e-9")  # the proof's own arithmetic (high-water mark, drawdowns)


def _close(left: Decimal, right: Decimal, tolerance: Decimal = _SAME) -> bool:
    return abs(left - right) <= tolerance * max(abs(right), Decimal(1))


def _epoch_index(rows: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
    """Base-100 path of the summed values of every epoch's own observation trace."""

    periods: list[ValuePeriod] = []
    for row in rows:
        trace = row.get("observation_trace")
        links = trace.get("links") if isinstance(trace, Mapping) else None
        member = "|".join(
            str(row.get(k)) for k in ("account_id", "strategy_id", "effective_start")
        )
        for link in links or []:
            capital = Decimal(str(link["base_nav"])) + Decimal(
                str(link["beginning_flow"])
            )
            periods.append(
                ValuePeriod(
                    member,
                    date.fromisoformat(str(link["start_date"])),
                    date.fromisoformat(str(link["end_date"])),
                    capital,
                    capital * Decimal(str(link["factor"])),
                )
            )
    if not periods:
        return {}
    level = Decimal(100)
    path = {min(p.start_date for p in periods).isoformat(): level}
    for item in summed_value_composite(on_common_grid(periods)):
        level *= 1 + item.period_return
        path[item.end_date.isoformat()] = level
    return path


def hwm_series_check(
    proof: Mapping[str, Any], epoch_rows: Sequence[Mapping[str, Any]] | None
) -> list[str]:
    """Why a governed HWM proof may not publish; empty means it may.

    Mechanical, never a question to anyone: the path's high-water mark is its running
    maximum, its drawdowns recompute from its index, its headline figures are those of
    the path, and it agrees on every common date with the summed value of every
    epoch in the account manifest, closed ones included.
    """

    path = proof.get("index_path")
    if not isinstance(path, list) or not path:
        return ["the proof has no index path"]
    try:
        peak = worst = Decimal(0)
        values: dict[str, Decimal] = {}
        previous = ""
        for row in path:
            day, index = str(row["as_of"]), Decimal(str(row["index"]))
            if day <= previous or index <= 0:
                return [f"the path is not a dated positive series at {day}"]
            previous, values[day] = day, index
            peak = max(peak, index)
            drawdown = index / peak - 1
            worst = min(worst, drawdown)
            if not _close(Decimal(str(row["hwm"])), peak):
                return [f"the high-water mark of {day} is not the running maximum"]
            if not _close(Decimal(str(row["drawdown"])), drawdown):
                return [f"the drawdown of {day} does not recompute"]
        stated = {
            "current_index": index,
            "current_hwm": peak,
            "current_drawdown": drawdown,
            "maximum_drawdown": worst,
        }
        reasons = [
            f"{name} is not the path's"
            for name, value in stated.items()
            if not _close(Decimal(str(proof[name])), value)
        ]
        if previous != proof.get("complete_through"):
            reasons.append("the last day of the path is not complete_through")
        with localcontext() as ctx:
            ctx.prec = 50
            epochs = _epoch_index(epoch_rows or [])
        if not epochs:
            return [*reasons, "no epoch values to check the index against"]
        first = min(values)
        if min(epochs) != first:
            reasons.append(
                f"the index starts {first} but the first funded epoch {min(epochs)}"
            )
        # both rebased to the first common date
        common = sorted(set(values) & set(epochs))
        if not common or previous not in epochs:
            return [*reasons, "the index and the epoch values share no closing date"]
        scale = values[common[0]] / epochs[common[0]]
        off = [
            day
            for day in common
            if abs(values[day] / (epochs[day] * scale) - 1) > INDEX_AGREEMENT_TOLERANCE
        ]
        if off:
            reasons.append(
                f"{len(off)} days differ from the summed epoch values by more than "
                f"{INDEX_AGREEMENT_TOLERANCE} ({off[0]} to {off[-1]})"
            )
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return ["the proof or the epoch values are malformed"]
    return reasons


def receipt_missing_points(
    receipts: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, str]]:
    """The (strategy, date) missing source days the epoch HPR receipts declare."""

    points: list[dict[str, str]] = []
    for outer in receipts or []:
        receipt = outer.get("receipt") if isinstance(outer, Mapping) else None
        spans = (
            receipt.get("span_return_receipts")
            if isinstance(receipt, Mapping)
            else None
        )
        for span in spans if isinstance(spans, list) else []:
            if isinstance(span, Mapping):
                points.append(
                    {
                        "strategy_id": str(outer.get("strategy_id")),
                        "date": str(span.get("missing_source_date")),
                    }
                )
    return points


def apply_hwm_series_check(
    proof: Mapping[str, Any],
    epoch_rows: Sequence[Mapping[str, Any]] | None,
    gap_bounds_bytes: bytes,
    missing_daily_points: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The proof with its check state; a failure warns and leaves it pending.

    ``missing_daily_points`` are the span-filled days the epoch receipts declare: each
    must be one the gap-bounds contract bounds, or a missing day could hide a peak.
    """

    reasons = hwm_series_check(proof, epoch_rows)
    if not reasons and missing_daily_points is not None:
        bounded = {
            (str(p["strategy_id"]), str(p["date"]))
            for p in json.loads(gap_bounds_bytes)["points"]
        }
        unbounded = sorted(
            {(str(p["strategy_id"]), str(p["date"])) for p in missing_daily_points}
            - bounded
        )
        if unbounded:
            reasons = [f"filled days without a bound: {unbounded[:3]}"]
    if reasons:
        print(f"WARNING: high-water mark not published: {reasons}", file=sys.stderr)
    return {**proof, "financial_acceptance": CHECK_PENDING if reasons else CHECK_PASSED}


def numerical_from_governed_proof(
    proof: Mapping[str, Any], assessment: Mapping[str, Any]
) -> dict[str, Any]:
    """The numeric HWM of a bounded-gap perimeter, read from the governed path.

    The governed index is base 100 with signed non-positive drawdowns; the summary
    carries the legacy base-1 index and positive drawdown fractions.
    """

    with localcontext() as ctx:
        ctx.prec = 34
        ctx.rounding = ROUND_HALF_EVEN
        return {
            "hwm_index": decimal_text(Decimal(str(proof["current_index"])) / 100),
            "hwm_current_drawdown": decimal_text(
                -Decimal(str(proof["current_drawdown"]))
            ),
            "hwm_maximum_drawdown": decimal_text(
                -Decimal(str(proof["maximum_drawdown"]))
            ),
            "hwm_numerical_status": "AVAILABLE",
            "hwm_numerical_basis": GOVERNED_BASIS,
            "hwm_gap_bound": {
                "input_sha256": assessment["input_sha256"],
                "governed_receipt_sha256": proof["receipt_sha256"],
                "strategies": assessment["strategies"],
            },
        }


def governed_numerical_without_envelope(
    proof: Mapping[str, Any] | None,
    gap_bounded: tuple[Mapping[str, Any], Mapping[str, Any]] | None,
    gap_bounds_path: Path,
) -> dict[str, Any] | None:
    """The governed numbers when the catalog has no ``hwm_inputs`` envelope, or None."""

    if not (
        proof is not None
        and proof.get("status") == "AVAILABLE"
        and proof.get("financial_acceptance") == CHECK_PASSED
    ):
        return None
    if gap_bounded is None:
        digest = hashlib.sha256(gap_bounds_path.read_bytes()).hexdigest()
        return numerical_from_governed_proof(
            proof, {"input_sha256": digest, "strategies": {}}
        )
    if not proof_covers_spans(proof, gap_bounded[1]):
        return None
    return numerical_from_governed_proof(proof, gap_bounded[0])
