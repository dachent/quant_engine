"""The port method closes on small synthetic inputs (invented accounts, prices and dates)."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import portfolio_model_vs_actual_ports as ports  # noqa: E402

DAYS = ["2026-03-02", "2026-03-03", "2026-03-04"]


def _ledger() -> dict:
    money = lambda v: {"value": str(v), "currency": "USD"}  # noqa: E731
    return {
        "securities": [{"security_id": "s", "currency": "USD"}],
        "nav_observations": [
            {"account_id": "a", "strategy_id": "x", "as_of_date": d, "nav": money(v)}
            for d, v in zip(DAYS, (1000, 1012, 1001))
        ],
        "positions": [
            {
                "account_id": "a",
                "security_id": "s",
                "asset_category": "STK",
                "as_of_date": d,
                "quantity": "10",
                "mark_price": str(p),
            }
            for d, p in zip(DAYS, (100, 101, 100))
        ],
        "financing_liability_observations": [],
        "flows": [],
        "transactions": [],
    }


def test_the_daily_epoch_closes_to_the_gap() -> None:
    returns = {DAYS[1]: 0.012, DAYS[2]: -0.0109}
    model = {DAYS[1]: 0.005, DAYS[2]: -0.004}
    gaps = ports.daily_gap(
        "aif", ports.bridge(_ledger(), {}, "x"), returns, model, DAYS[1], DAYS[2]
    )
    out = ports.epoch("aif", gaps, DAYS[1])
    assert out["days"] == 2
    assert sum(c["pp"] for c in out["components"]) == pytest.approx(out["gap_pp"])


def test_the_daily_epoch_refuses_inputs_that_stop_short() -> None:
    rows = ports.bridge(_ledger(), {}, "x")
    with pytest.raises(ports.PortError, match="do not reach"):
        ports.daily_gap(
            "aif",
            rows,
            {DAYS[1]: 0.0, DAYS[2]: 0.0},
            {DAYS[1]: 0.0, DAYS[2]: 0.0},
            DAYS[1],
            "2026-03-05",
        )


def test_qsi_week_split_closes() -> None:
    previous, week = "2026-03-06", "2026-03-13"

    def bar(price: float) -> dict:
        return {"Open": price, "Close": price, "Adj Close": price}

    prices = {
        t: {previous: bar(100), "2026-03-09": bar(101), week: bar(103)}
        for t in (*ports.QSI_TICKERS, "UPW")
    }
    nav = lambda d, v: {  # noqa: E731
        "account_id": "a",
        "strategy_id": "qsi",
        "as_of_date": d,
        "nav": {"value": str(v)},
    }
    ledger = {
        "nav_observations": [nav(previous, 1000), nav(week, 1010)],
        "positions": [],
        "transactions": [
            {
                "account_id": "a",
                "symbol": "TQQQ",
                "kind": "Buy",
                "event_date": "2026-03-09",
                "quantity": "9",
                "execution_price": "101.5",
                "fees_and_commission": "1",
            }
        ],
    }
    row = {"gross": 0.02, "net": 0.019, "weights": {"TQQQ": 1.0}}
    out = ports.qsi(ledger, {previous: row, week: row}, prices, previous, week)
    total = sum(c["pp"] for c in out["components"])
    assert total == pytest.approx(out["gap_pp"])
    assert out["account_pct"] == pytest.approx(1.0)


def test_volatis_waterfall_closes() -> None:
    base, end = ports.VOLATIS_BASE, "2026-09-21"
    nav = lambda d, v: {  # noqa: E731
        "strategy_id": "volatis-strategy",
        "as_of_date": d,
        "nav": {"value": str(v)},
    }
    ledger = {
        "nav_observations": [
            nav(d, v)
            for d, v in (
                (base, 1000),
                ("2026-09-18", 1000),
                ("2026-09-19", 1000),
                ("2026-09-20", 1000),
                (end, 1020),
            )
        ],
        "capital_anchors": [],
        "transactions": [],
    }
    order = {
        "activity_type": "order",
        "fund": ports.VOLATIS_FUND,
        "transaction": "t",
        "filled_at": f"{base}T19:55:00",
    }
    activity = [
        {
            "activity_type": "filled_txn",
            "fund": ports.VOLATIS_FUND,
            "type": "RBLNC",
            "id": "t",
        },
        {**order, "symbol": "TQQQ", "quantity": "10", "cost_basis": "1000"},
        {**order, "symbol": "$USD", "quantity": "1", "cost_basis": "1"},
    ]
    bar = lambda p: {"Close": p, "Adj Close": p, "Dividends": 0}  # noqa: E731
    prices = {"TQQQ": {base: bar(100), "2026-09-18": bar(100), end: bar(103)}}
    out = ports.volatis(ledger, activity, prices, end)
    total = sum(c["ordered_simple_pp"] for c in out["ordered_waterfall_simple_pp"])
    assert total == pytest.approx(out["gap_pp"])
    assert out["model_pct"] == pytest.approx(3.0)
    assert out["dollar_chains"]["nav_end"] == 1020
