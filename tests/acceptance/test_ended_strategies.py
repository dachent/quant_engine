"""A strategy the owner shut down: shown at zero with its history, its cash still counted."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from acceptance.validate import checks

CUTOFF = date(2026, 12, 18)  # a Friday


def _epoch(account: str, strategy: str, start: str, end: str | None) -> dict[str, Any]:
    return {
        "account_id": account,
        "strategy_id": strategy,
        "effective_start": start,
        "effective_end": end,
        "product_epoch_disposition": "INCLUDED_PRODUCT_EPOCH",
    }


def _context(report: dict[str, Any], panel: dict[str, Any] | None = None) -> Any:
    rows = [
        _epoch("A", "alpha", "2026-01-02", None),
        _epoch("B", "beta", "2026-01-02", "2026-12-06"),  # a Sunday
        _epoch("M", "beta", "2026-01-02", "2026-12-06"),
        _epoch("M", "alpha", "2026-12-07", None),
    ]
    report.setdefault(
        "account_summary",
        [
            {"account_id": "A", "latest_value_usd": "100"},
            {"account_id": "M", "latest_value_usd": "50"},
            {"account_id": "B", "latest_value_usd": "30"},
        ],
    )
    return checks.Context(
        gen=SimpleNamespace(  # type: ignore[arg-type]
            report=report,
            panel=panel or {},
            external=SimpleNamespace(crosswalk={"rows": rows}, crosswalk_path="x.json"),
        ),
        cutoff=CUTOFF,
        cutoff_source="test",
    )


def test_only_the_account_no_strategy_took_over_releases_its_cash() -> None:
    context = _context({})
    reference = checks.universe(context)
    assert reference is not None
    assert reference.ended_strategies == {"beta": date(2026, 12, 6)}
    assert reference.released_accounts == {"B": date(2026, 12, 6)}
    assert reference.reported_strategies == {"alpha", "beta"}
    assert checks.released_cash(context) == Decimal("30")


@pytest.mark.parametrize(
    "change",
    [
        {"effective_end": None},
        {"effective_end": "2026-12-18"},
        {"effective_end": "unreadable"},
        {"product_epoch_disposition": "EXCLUDED_IMMATERIAL"},
    ],
)
def test_one_epoch_that_is_not_a_plain_ended_one_keeps_the_strategy_out(
    change: dict[str, Any],
) -> None:
    rows = [_epoch("B", "beta", "2026-01-02", "2026-12-06")]
    rows.append(_epoch("C", "beta", "2026-01-02", "2026-12-06") | change)
    assert checks._ended_by(rows, "strategy_id", CUTOFF) == {}


@pytest.mark.parametrize(
    ("end", "found"),
    [
        ("2026-12-04", 0),  # the last weekday of its epoch
        ("2026-12-06", 0),
        ("2026-12-03", 1),  # stops short of its own end
        ("2026-12-18", 1),  # runs on after the strategy was closed
    ],
)
def test_an_ended_strategy_is_held_to_its_own_end(end: str, found: int) -> None:
    row = {
        "strategy_id": "beta",
        "account_live_status": "AVAILABLE",
        "account_live_observed_end": end,
    }
    context = _context({"strategy_summary": [row]})
    assert len(list(checks.check_account_live_window(context))) == found


@pytest.mark.parametrize(("systematic", "found"), [("180", 0), ("150", 1)])
def test_the_systematic_total_must_include_the_released_cash(
    systematic: str, found: int
) -> None:
    report = {
        "allocation_history": [{"scope": "SYSTEMATIC", "current_value_usd": "180"}],
        "hwm_summary": {"governed_perimeter_value_usd": "150"},
        "strategy_summary": [
            {"strategy_id": "alpha", "current_value_usd": "150"},
            {"strategy_id": "beta", "current_value_usd": "0"},
        ],
        "twr_mwr": [
            {"account_id": "A", "strategy_id": "alpha", "effective_end": None},
            {"account_id": "M", "strategy_id": "alpha", "effective_end": None},
        ],
    }
    context = _context(report, {"capital": {"systematic": systematic}})
    assert len(list(checks.check_allocation_sum(context))) == found
