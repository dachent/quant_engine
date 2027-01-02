"""E2 (#895, #899): does an unavailable hwm_summary come with a proof that passed its check?

A governed PORT-HWM-4 proof publishes when it agrees with the epochs it is built from,
recomputed here from the panel and never read from a builder's stated flag:

* the proof is AVAILABLE and states ``financial_acceptance == CHECK_PASSED``;
* its high-water mark is the running maximum of its index, its drawdowns recompute, its
  headline figures are the path's, and its last day is ``complete_through``;
* its path starts on the first funded day of any account-manifest epoch and agrees with
  the summed values of every epoch, closed ones included, on every common date;
* the panel's missing daily points are each a day of the proof's path with exactly one
  safe bound in ``contracts/portfolio-hwm-gap-bounds-v1.json``.

Nobody is asked anything: a failure is a finding with its reasons.  Pure functions; the
caller reads the files.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any

AGREEMENT_TOLERANCE = Decimal("0.01")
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


def _epoch_levels(rows: Sequence[Mapping[str, Any]]) -> dict[str, Decimal]:
    """Base-1 path of every epoch's factors, linked over stretches no member values across."""

    spans: list[tuple[str, str, str, Decimal, Decimal]] = []
    for row in rows:
        trace = row.get("observation_trace") or {}
        member = "|".join(
            str(row.get(k)) for k in ("account_id", "strategy_id", "effective_start")
        )
        for link in trace.get("links") or []:
            capital = Decimal(str(link["base_nav"])) + Decimal(
                str(link["beginning_flow"])
            )
            start, end = str(link["start_date"]), str(link["end_date"])
            date.fromisoformat(start), date.fromisoformat(end)
            spans.append((member, start, end, capital, Decimal(str(link["factor"]))))
    if not spans:
        return {}
    spans.sort(key=lambda s: (s[1], s[2]))
    level, reach = Decimal(1), spans[0][2]
    levels = {spans[0][1]: level}
    stretch: dict[str, list[tuple[str, Decimal, Decimal]]] = {}

    def close() -> None:
        nonlocal level
        capital = value = Decimal(0)
        for links in stretch.values():
            links.sort()
            opening = closing = links[0][1]
            if all(c > 0 for _e, c, _f in links):
                for _e, _c, factor in links:
                    closing *= factor
            else:
                closing += sum((c * f - c for _e, c, f in links), Decimal(0))
            capital += opening
            value += closing
        if capital:
            level *= value / capital
        levels[reach] = level

    for member, start, end, capital_, factor in spans:
        if stretch and start >= reach:
            close()
            stretch.clear()
        reach = max(reach, end)
        stretch.setdefault(member, []).append((end, capital_, factor))
    close()
    return levels


def _series_reasons(
    proof: Mapping[str, Any], epoch_rows: Sequence[Mapping[str, Any]]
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
    return reasons + _epoch_reasons(values, previous, epoch_rows)


def _epoch_reasons(
    values: Mapping[str, Decimal], last: str, epoch_rows: Sequence[Mapping[str, Any]]
) -> list[str]:
    try:
        levels = _epoch_levels(epoch_rows)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return ["the epoch values are malformed"]
    if not levels:
        return ["no epoch values to check the index against"]
    reasons = []
    first = min(values)
    if min(levels) != first:
        reasons.append(
            f"the index starts {first} but the first funded epoch {min(levels)}"
        )
    common = sorted(set(values) & set(levels))
    if not common or last not in levels:
        return reasons + ["the index and the epoch values share no closing date"]
    scale = values[common[0]] / levels[common[0]]
    off = [
        day
        for day in common
        if abs(values[day] / (levels[day] * scale) - 1) > AGREEMENT_TOLERANCE
    ]
    if off:
        reasons.append(
            f"{len(off)} days differ from the summed epoch values by more than "
            f"{AGREEMENT_TOLERANCE} ({off[0]} to {off[-1]})"
        )
    return reasons


def verify_acceptance(
    proof: Mapping[str, Any] | None,
    panel_missing: Sequence[Mapping[str, Any]] | None,
    epoch_rows: Sequence[Mapping[str, Any]] | None,
    bounds: Mapping[str, Any] | None,
) -> list[str]:
    """Reasons the proof did NOT pass its check; empty means E2 may clear."""

    if not isinstance(proof, Mapping) or proof.get("status") != "AVAILABLE":
        return ["the governed proof is absent or not AVAILABLE"]
    reasons = _series_reasons(proof, epoch_rows or [])
    if proof.get("financial_acceptance") != CHECK_PASSED:
        reasons.append(
            f"the proof's financial acceptance is {proof.get('financial_acceptance')!r}"
        )
    shown = {_point_key(p) for p in (panel_missing or ()) if isinstance(p, Mapping)}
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
