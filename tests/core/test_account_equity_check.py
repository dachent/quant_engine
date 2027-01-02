"""The per-account, per-day comparison of strategy values with broker equity."""

import account_equity_check as check


def _row(account: str, values: dict[str, str]) -> dict[str, object]:
    days = sorted(values)
    return {
        "account_id": account,
        "observation_trace": {
            "links": [
                {
                    "start_date": before,
                    "base_nav": values[before],
                    "end_date": after,
                    "ending_nav": values[after],
                }
                for before, after in zip(days, days[1:], strict=False)
            ]
        },
    }


def _nav(account: str, provider: str, day: str, value: str) -> dict[str, object]:
    return {
        "account_id": account,
        "provider_id": provider,
        # Quantbase's account NAV is one fund's price history
        "source_artifact_id": f"{account}_pricehistory.csv"
        if provider == "quantbase"
        else "nav.csv",
        "as_of_date": day,
        "nav": {"status": "AVAILABLE", "value": value},
    }


ROWS = [
    _row("account-q", {"d1": "100", "d2": "110"}),
    _row("account-q-fund", {"d1": "50", "d2": "40"}),
    _row("account-i-s1", {"d1": "70", "d2": "80"}),
]


def test_a_difference_is_reported_with_its_amount() -> None:
    nav = [_nav("account-i", "ibkr", "d1", "70"), _nav("account-i", "ibkr", "d2", "60")]
    (found,) = check.mismatches(ROWS, nav)
    assert found["largest_difference_usd"] == "20.00"
    assert found["days_mismatched"] == 1
    assert check.reconciliation_row([found])["status"].startswith("WARN")


def test_a_live_fund_nav_is_compared_with_its_own_line_and_the_rest_is_stated() -> None:
    nav = [
        _nav("account-q", "quantbase", "d1", "100"),
        _nav("account-q", "quantbase", "d2", "110"),
    ]
    assert check.mismatches(ROWS, nav) == []
    assert check.held_outside(ROWS, nav) == [
        {
            "account_id": "account-q",
            "first_day": "d1",
            "last_day": "d2",
            "largest_day": "d1",
            "largest_usd": "50.00",
        }
    ]
