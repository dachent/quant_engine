"""E2 (#895, #899): does an unavailable hwm_summary come with a proof that passed its check?

A governed PORT-HWM-4 proof publishes when it reproduces the reference series, recomputed
here from the bytes and never read from a builder's stated flag:

* the proof is AVAILABLE, states ``financial_acceptance == CHECK_PASSED`` and pins the
  reference file's sha256;
* its high-water mark is the running maximum of its index, its drawdowns recompute, its
  headline figures are the path's, and its last day is ``complete_through``;
* every reference point is reproduced within the reference's tolerance;
* the panel's missing daily points are among the reference's, each a day of the proof's
  path with exactly one safe bound in ``contracts/portfolio-hwm-gap-bounds-v1.json``.

Nobody is asked anything: a failure is a finding with its reasons.  Pure functions; the
caller reads the files.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

SERIES_SCHEMA = "portfolio-hwm-accepted-series/1"
_SAME = Decimal("1e-9")
CHECK_PASSED = "CHECK_PASSED"
ADMITTED_ORIGINS = frozenset(
    {"ADMITTED_ALTERNATE_SOURCE", "DERIVED_BRIDGE_WITH_CLOSURE"}
)


def _dec(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float, Decimal)):
        return None
    try:
        out = Decimal(str(value))
    except InvalidOperation:
        return None
    return out if out.is_finite() else None


def _point_key(point: Mapping[str, Any]) -> tuple[str, str]:
    return (str(point.get("strategy_id")), str(point.get("date")))


def _bound_is_safe(point: Mapping[str, Any]) -> bool:
    if point.get("origin") not in ADMITTED_ORIGINS:
        return False
    names = (
        "nav",
        "range_low",
        "range_high",
        "prior_high",
        "max_observed_closure_error",
    )
    values = {n: _dec(point.get(n)) for n in names}
    if any(v is None for v in values.values()):
        return False
    nav, low, high, prior, closure = (values[n] for n in names)
    assert nav is not None and low is not None and high is not None
    assert prior is not None and closure is not None
    if not (0 < low <= nav <= high) or prior <= 0 or closure < 0:
        return False
    bound = closure
    if point.get("tolerance_relative") is not None:
        tolerance = _dec(point.get("tolerance_relative"))
        if tolerance is None or tolerance < 0:
            return False
        bound = max(closure, tolerance)
    return Fraction(high) * (1 + Fraction(bound)) < Fraction(prior)


def _close(left: Decimal, right: Decimal, tolerance: Decimal = _SAME) -> bool:
    return abs(left - right) <= tolerance * max(abs(right), Decimal(1))


def _series_reasons(
    proof: Mapping[str, Any], reference: Mapping[str, Any]
) -> list[str]:
    path = proof.get("index_path")
    if not isinstance(path, list) or not path:
        return ["the proof has no index path"]
    peak = worst = Decimal(0)
    values: dict[str, Decimal] = {}
    previous = ""
    for row in path:
        day = str(row.get("as_of"))
        index, hwm, drawdown = (_dec(row.get(k)) for k in ("index", "hwm", "drawdown"))
        if day <= previous or index is None or index <= 0:
            return [f"the path is not a dated positive series at {day}"]
        previous, values[day] = day, index
        peak = max(peak, index)
        worst = min(worst, index / peak - 1)
        if hwm is None or not _close(hwm, peak):
            return [f"the high-water mark of {day} is not the running maximum"]
        if drawdown is None or not _close(drawdown, index / peak - 1):
            return [f"the drawdown of {day} does not recompute"]
    reasons = []
    index = values[previous]
    for name, value in (
        ("current_index", index),
        ("current_hwm", peak),
        ("current_drawdown", index / peak - 1),
        ("maximum_drawdown", worst),
    ):
        stated = _dec(proof.get(name))
        if stated is None or not _close(stated, value):
            reasons.append(f"{name} is not the path's")
    if previous != proof.get("complete_through"):
        reasons.append("the last day of the path is not complete_through")
    tolerance = _dec(reference.get("tolerance_relative"))
    points = reference.get("points")
    if tolerance is None or not isinstance(points, list) or not points:
        return reasons + ["the reference states no points or no tolerance"]
    restated = [
        str(day)
        for day, value in points
        if day not in values
        or (accepted := _dec(value)) is None
        or not _close(values[day], accepted, tolerance)
    ]
    if restated:
        reasons.append(
            f"{len(restated)} reference days are not reproduced "
            f"({restated[0]} to {restated[-1]})"
        )
    return reasons


def verify_acceptance(
    proof: Mapping[str, Any] | None,
    panel_missing: Sequence[Mapping[str, Any]] | None,
    reference: Mapping[str, Any] | None,
    bounds: Mapping[str, Any] | None,
    reference_sha256: str | None = None,
) -> list[str]:
    """Reasons the proof did NOT pass its check; empty means E2 may clear."""

    if not isinstance(proof, Mapping) or proof.get("status") != "AVAILABLE":
        return ["the governed proof is absent or not AVAILABLE"]
    if not isinstance(reference, Mapping):
        return ["the reference series is absent or unreadable"]
    reasons = _series_reasons(proof, reference)
    if proof.get("financial_acceptance") != CHECK_PASSED:
        reasons.append(
            f"the proof's financial acceptance is {proof.get('financial_acceptance')!r}"
        )
    if (
        reference_sha256 is None
        or proof.get("accepted_series_sha256") != reference_sha256
    ):
        reasons.append("the proof's accepted_series_sha256 is not the reference's")
    if reference.get("schema") != SERIES_SCHEMA:
        reasons.append("the reference has another schema")
    if reference.get("policy_id") != proof.get("policy_id"):
        reasons.append("the reference names another policy")
    recorded = reference.get("missing_daily_points")
    if not isinstance(recorded, list):
        return reasons + ["the reference states no missing daily points"]
    recorded_keys = {_point_key(p) for p in recorded if isinstance(p, Mapping)}
    if len(recorded_keys) != len(recorded):
        reasons.append("the recorded missing points repeat or are malformed")
    shown = {_point_key(p) for p in (panel_missing or ()) if isinstance(p, Mapping)}
    if not shown <= recorded_keys:
        reasons.append("the panel has missing daily points without a bound")
    path_dates = {
        str(r.get("as_of"))
        for r in proof.get("index_path") or []
        if isinstance(r, Mapping)
    }
    if any(date not in path_dates for _, date in shown):
        reasons.append("a missing day is not a point of the proof's own path")
    points = bounds.get("points") if isinstance(bounds, Mapping) else None
    if not isinstance(points, list):
        return reasons + ["the gap bounds document is absent or unreadable"]
    for key in sorted(shown):
        matches = [p for p in points if isinstance(p, Mapping) and _point_key(p) == key]
        if len(matches) != 1 or not _bound_is_safe(matches[0]):
            reasons.append(f"the gap bound for {key[0]} {key[1]} is absent or unsafe")
    return reasons
