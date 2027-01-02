"""The account's margin debit belongs to the sleeves holding positions, and shows if dropped."""

from __future__ import annotations

from decimal import Decimal

import account_equity_check
import build_sleeve_account_facts as facts_builder
import sleeve_nav

PARENT = "account-abc"


def _row(day: str, nav: str, value: str, flow_in: str = "0") -> dict[str, object]:
    return {
        "day": day,
        "event": "",
        "value": value,
        "flow_in": flow_in,
        "flow_out": "0",
        "nav_prev": "0",
        "nav_end": nav,
        "nav_end_after_alloc": nav,
    }


def _account(day: str, end: str) -> sleeve_nav.AccountDay:
    zero = Decimal(0)
    return sleeve_nav.AccountDay(day, zero, Decimal(end), zero, zero, zero, zero)


def test_debit_is_split_by_position_value_and_repaid() -> None:
    days = ["2026-01-05", "2026-01-06"]
    sleeves = [
        {
            "account_id": f"{PARENT}-a",
            "days": [_row(days[0], "300", "300", "300"), _row(days[1], "300", "300")],
        },
        {
            "account_id": f"{PARENT}-b",
            "days": [_row(days[0], "100", "100", "100"), _row(days[1], "100", "100")],
        },
    ]
    carried = {day: Decimal(400) for day in days}
    # 100 borrowed on the first day, fully repaid on the second
    figures = {days[0]: _account(days[0], "300"), days[1]: _account(days[1], "400")}
    flows: list[dict[str, object]] = []
    facts_builder._net_margin_loan(
        sleeves, flows, carried, figures, days, f"{PARENT}-unallocated"
    )
    first, second = sleeves[0]["days"]
    assert (first["margin_loan"], first["nav_end_after_alloc"]) == ("75", "225")
    assert (first["flow_in"], first["flow_out"]) == ("300", "-75")
    assert (second["margin_loan"], second["nav_end_after_alloc"]) == ("0", "300")
    assert second["flow_in"] == "75" and second["nav_prev"] == "-75"
    assert carried == {days[0]: Decimal(300), days[1]: Decimal(400)}
    assert len(flows) == 8


def test_a_dropped_loan_is_reported_with_its_amount() -> None:
    rows = [
        {
            "account_id": f"{PARENT}-a",
            "observation_trace": {
                "links": [
                    {
                        "start_date": "2026-01-05",
                        "base_nav": "300",
                        "end_date": "2026-01-06",
                        "ending_nav": "300",
                    }
                ]
            },
        }
    ]
    observations = [
        {
            "account_id": PARENT,
            "as_of_date": day,
            "nav": {"status": "AVAILABLE", "value": "225"},
        }
        for day in ("2026-01-05", "2026-01-06")
    ]
    facts = {
        "parent_account_id": PARENT,
        "perimeter_account": {"days": [{"day": "2026-01-06", "nav_end": "-75"}]},
    }
    found = account_equity_check.mismatches(rows, observations, facts)
    assert found[0]["largest_difference_usd"] == "75.00"
    result = account_equity_check.reconciliation_row(found)
    assert result["status"].startswith("WARN")
    assert result["maximum_absolute_difference"] == "75.00"
