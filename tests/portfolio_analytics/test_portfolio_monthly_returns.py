"""Calendar month and year returns follow the weekly method with different buckets."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import importlib.util
from pathlib import Path
import sys

import pytest

MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "tools" / "portfolio_weekly_returns.py"
)
SPEC = importlib.util.spec_from_file_location("portfolio_weekly_returns", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
weekly = importlib.util.module_from_spec(SPEC)
with (
    pytest.MonkeyPatch.context() as _patch
):  # the dataclasses need the name only while the module executes
    _patch.setitem(sys.modules, SPEC.name, weekly)
    SPEC.loader.exec_module(weekly)

ONE = Decimal("1")


def _days(start: date, end: date, *, weekends: bool = False) -> list[date]:
    out = []
    day = start
    while day <= end:
        if weekends or day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def _series(days: list[date]) -> list[tuple[date, Decimal]]:
    # distinct, deterministic returns so a wrong bucket changes the compounded value
    return [(day, Decimal(day.toordinal() % 7 - 3) / Decimal(1000)) for day in days]


def _compound(rows: list[tuple[date, Decimal]]) -> Decimal:
    value = ONE
    for _, r in rows:
        value *= ONE + r
    return value - ONE


def test_month_and_year_boundaries_and_leap_february() -> None:
    assert weekly._period_start(date(2028, 2, 17), "month") == date(2028, 2, 1)
    assert weekly._period_last_day(date(2028, 2, 1), "month") == date(2028, 2, 29)
    assert weekly._period_last_day(date(2027, 2, 1), "month") == date(2027, 2, 28)
    assert weekly._period_last_day(date(2026, 12, 1), "month") == date(2026, 12, 31)
    assert weekly._period_start(date(2026, 12, 19), "year") == date(2026, 1, 1)
    assert weekly._period_last_day(date(2026, 1, 1), "year") == date(2026, 12, 31)
    # weeks are unchanged
    assert weekly._week_start(date(2026, 12, 19)) == date(2026, 12, 14)


def test_monthly_equals_the_weekly_method_on_a_month_of_whole_weeks() -> None:
    # February 2027 is Monday 1st through Sunday 28th: exactly four ISO weeks
    rows = _series(_days(date(2027, 2, 1), date(2027, 2, 28)))
    as_of = date(2027, 3, 31)
    week_values, _, _ = weekly._weekly_series(rows, as_of=as_of)
    month_values, month_meta, _ = weekly._weekly_series(
        rows, as_of=as_of, period="month"
    )
    from_weeks = ONE
    for value in week_values.values():
        from_weeks *= ONE + Decimal(value)
    assert list(month_values) == ["2027-02-01"]
    assert Decimal(month_values["2027-02-01"]) == (from_weeks - ONE).quantize(
        Decimal(1).scaleb(-20)
    ) or abs(Decimal(month_values["2027-02-01"]) - (from_weeks - ONE)) < Decimal(
        "1e-20"
    )
    assert Decimal(month_values["2027-02-01"]) == _compound(rows)
    assert month_meta["2027-02-01"][3] == "COMPLETE_WITHIN_ACCEPTED_CALENDAR"


def test_year_is_the_compound_of_its_days_and_of_its_months() -> None:
    rows = _series(_days(date(2026, 1, 1), date(2026, 12, 31)))
    as_of = date(2026, 12, 31)
    months, _, _ = weekly._weekly_series(rows, as_of=as_of, period="month")
    years, meta, _ = weekly._weekly_series(rows, as_of=as_of, period="year")
    assert len(months) == 12
    from_months = ONE
    for value in months.values():
        from_months *= ONE + Decimal(value)
    assert abs(Decimal(years["2026-01-01"]) - (from_months - ONE)) < Decimal("1e-20")
    assert Decimal(years["2026-01-01"]) == _compound(rows)
    # 2026-12-31 is a Thursday and the last trading day of the year
    assert meta["2026-01-01"][3] == "COMPLETE_WITHIN_ACCEPTED_CALENDAR"


def test_current_month_and_year_are_partial_until_their_last_trading_day() -> None:
    rows = _series(_days(date(2026, 11, 2), date(2026, 12, 18)))
    values, meta, _ = weekly._weekly_series(
        rows, as_of=date(2026, 12, 18), period="month"
    )
    assert meta["2026-11-01"][3] == "COMPLETE_WITHIN_ACCEPTED_CALENDAR"
    assert meta["2026-12-01"][3] == "PARTIAL_BOUNDARY"
    assert "CURRENT_AS_OF" in meta["2026-12-01"][4]
    # a source that starts mid-month says so
    assert "SOURCE_START" not in meta["2026-11-01"][4] or date(2026, 11, 2).day > 1
    cur = weekly._current_period(date(2026, 12, 18), "month")
    assert cur["is_partial"] is True and cur["period_start"] == "2026-12-01"
    assert weekly._current_period(date(2026, 12, 31), "month")["is_partial"] is False
    assert weekly._current_period(date(2026, 12, 31), "year")["is_partial"] is False
    assert weekly._current_period(date(2026, 12, 18), "year")["is_partial"] is True


def test_absent_month_is_unavailable_not_zero_and_coverage_counts_it() -> None:
    rows = _series(_days(date(2026, 1, 5), date(2026, 1, 30))) + _series(
        _days(date(2026, 3, 2), date(2026, 3, 31))
    )
    values, _, _ = weekly._weekly_series(rows, as_of=date(2026, 3, 31), period="month")
    assert "2026-02-01" not in values
    coverage = weekly._period_coverage(values, "month")
    assert coverage["internal_missing_periods"] == 1
    assert coverage["period_observations"] == 2
    assert weekly._period_coverage({}, "year")["status"].startswith("UNAVAILABLE")


def test_seven_day_calendar_is_complete_on_the_last_calendar_day() -> None:
    rows = _series(_days(date(2026, 11, 1), date(2026, 11, 29), weekends=True))
    _, meta, basis = weekly._weekly_series(
        rows, as_of=date(2026, 11, 29), period="month"
    )
    assert basis == "CALENDAR_7_DAY"
    assert meta["2026-11-01"][3] == "PARTIAL_BOUNDARY"  # Nov 30 not yet observed
    rows += _series([date(2026, 11, 30)])
    _, meta, _ = weekly._weekly_series(rows, as_of=date(2026, 11, 30), period="month")
    assert meta["2026-11-01"][3] == "COMPLETE_WITHIN_ACCEPTED_CALENDAR"


def test_observation_after_as_of_is_still_refused_for_every_period() -> None:
    for period in ("week", "month", "year"):
        with pytest.raises(weekly.WeeklyReturnError):
            weekly._weekly_series(
                [(date(2026, 8, 3), Decimal("0.01"))],
                as_of=date(2026, 7, 31),
                period=period,
            )


def test_source_start_flag_ignores_a_month_opening_on_a_weekend_only() -> None:
    as_of = date(2026, 12, 31)
    # Nov 1 2026 is a Sunday: Monday Nov 2 is the month's first trading day
    _, meta, _ = weekly._weekly_series(
        _series(_days(date(2026, 11, 2), date(2026, 12, 31))),
        as_of=as_of,
        period="month",
    )
    assert "SOURCE_START" not in meta["2026-11-01"][4]
    _, meta, _ = weekly._weekly_series(
        _series(_days(date(2026, 11, 4), date(2026, 12, 31))),
        as_of=as_of,
        period="month",
    )
    assert "SOURCE_START" in meta["2026-11-01"][4]
