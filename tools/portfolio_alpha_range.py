"""95% ranges for the alphas the panel shows.

Every range is an offset around the published alpha, so a cost conversion that shifts
the alpha shifts the range with it. No range accounts for how the factor set, ridge or
smoothness were chosen: they are held fixed, and ``ignores_model_selection`` says so.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from typing import Any

import numpy as np

MINIMUM_OBSERVATIONS = 24
MINIMUM_DEGREES_OF_FREEDOM = 12
RESAMPLES = 499


def _lag(count: int) -> int:
    return max(0, min(int(math.floor(4.0 * (count / 100.0) ** (2.0 / 9.0))), count - 1))


def unavailable(status: str) -> dict[str, Any]:
    return {"status": status, "method": None, "low_offset": None, "high_offset": None}


def _unsupported(count: int, effective_parameters: float) -> str | None:
    if count < MINIMUM_OBSERVATIONS:
        return "UNAVAILABLE_TOO_FEW_OBSERVATIONS"
    if effective_parameters > count / 2:
        return "UNAVAILABLE_PATH_TOO_FLEXIBLE"
    if count - effective_parameters < MINIMUM_DEGREES_OF_FREEDOM:
        return "UNAVAILABLE_TOO_FEW_OBSERVATIONS"
    return None


def _available(method: str, low: float, high: float, selected: bool) -> dict[str, Any]:
    if not (math.isfinite(low) and math.isfinite(high)) or high - low <= 1e-12:
        return unavailable("UNAVAILABLE_NO_RESIDUAL_VARIATION")
    return {
        "status": "AVAILABLE",
        "method": method,
        "low_offset": format(low, ".10f"),
        "high_offset": format(high, ".10f"),
        "ignores_model_selection": selected,
    }


def linear_range(
    weights: np.ndarray,
    residuals: np.ndarray,
    effective_parameters: float,
    periods_per_year: int,
    *,
    selected: bool,
) -> dict[str, Any]:
    """Newey-West range for an estimate that is ``weights @ returns``.

    For least squares this is the usual HAC intercept error; it applies unchanged to
    ridge and to the dynamic smoother, which are linear in the returns too.
    """

    count = len(residuals)
    reason = _unsupported(count, effective_parameters)
    if reason:
        return unavailable(reason)
    degrees = count - effective_parameters
    scores = weights * residuals * math.sqrt(count / degrees)
    variance = float(scores @ scores)
    lag = _lag(count)
    for offset in range(1, lag + 1):
        variance += (
            2.0
            * (1.0 - offset / (lag + 1.0))
            * float(scores[offset:] @ scores[:-offset])
        )
    # normal quantile with the usual small-sample widening towards Student t
    half = (1.96 + 2.4 / degrees) * math.sqrt(max(variance, 0.0)) * periods_per_year
    return _available("HAC_NEWEY_WEST", -half, half, selected)


def bootstrap_range(
    fitted: np.ndarray,
    residuals: np.ndarray,
    refit: Callable[[np.ndarray], np.ndarray],
    effective_parameters: float,
    periods_per_year: int,
    *,
    seed: str,
    selected: bool,
) -> dict[str, Any]:
    """Moving-block residual bootstrap that re-runs the estimator on each draw.

    ``refit`` takes one return series per row and gives one intercept per row.
    """

    count = len(residuals)
    reason = _unsupported(count, effective_parameters)
    if reason:
        return unavailable(reason)
    block = _lag(count) + 1
    centred = residuals - float(np.mean(residuals))
    generator = np.random.default_rng(int(seed[:16], 16))
    blocks = math.ceil(count / block)
    series = [fitted + residuals]
    for _ in range(RESAMPLES):
        starts = generator.integers(0, count - block + 1, size=blocks)
        index = (starts[:, None] + np.arange(block)).ravel()[:count]
        series.append(fitted + centred[index])
    intercepts = refit(np.stack(series))
    draws = intercepts[1:] - intercepts[0]
    low, high = np.quantile(draws, (0.025, 0.975)) * periods_per_year
    return _available(
        "MOVING_BLOCK_RESIDUAL_BOOTSTRAP", float(low), float(high), selected
    )


def single_factor_range(
    actual: Sequence[float], reference: Sequence[float], periods_per_year: int
) -> dict[str, Any]:
    """Range for the intercept of ``actual`` on one reference series."""

    values = np.asarray(actual, dtype=np.float64)
    design = np.column_stack(
        (np.ones(len(values)), np.asarray(reference, dtype=np.float64))
    )
    if len(values) < MINIMUM_OBSERVATIONS or np.linalg.matrix_rank(design) < 2:
        return unavailable("UNAVAILABLE_TOO_FEW_OBSERVATIONS")
    solve = np.linalg.solve(design.T @ design, design.T)
    residuals = values - design @ (solve @ values)
    return linear_range(solve[0], residuals, 2.0, periods_per_year, selected=False)
