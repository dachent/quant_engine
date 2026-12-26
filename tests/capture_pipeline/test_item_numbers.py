"""The per-provider numbers check on SYNTHETIC files: a good capture passes, the same capture with one thing lost fails."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
import json
from pathlib import Path
import sys
from typing import Any

import pytest

from tools import capture_pipeline as cp
from tools import capture_refresh as cr

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools")]
CUT = "2026-12-18"
DAYS = [date(2026, 12, 14) + timedelta(days=i) for i in range(5)]
SOURCES = cp.load_sources(ROOT / "contracts" / "capture-sources-v1.json", repo_root=ROOT)  # fmt: skip
Files = dict[str, str]


def _csv(*rows: str) -> str:
    return "\n".join(rows) + "\n"


def _us(day: date) -> str:
    return f"{day.month}/{day.day}/{day.year}"


def _p123() -> Files:
    head = "Date,Cash,Long MktVal,Short MktVal,Hedge MktVal,Total Equity,Accrued Dividends,# Positions"
    return {
        "strategy_1853536_perf.csv": _csv(
            head, *(f'{d},"40.00","60.00",0.00,0.00,"100.00",2.00,1' for d in DAYS)
        ),
        "strategy_1853536_transactions.csv": _csv(
            "Date,Symbol,Type,Shares,Price,Amount",
            "2026-12-21,BBB,BUY,1,5,-5.00",
            "2026-12-15,AAA,DIV,,,2.00",
            "2026-12-14,AAA,BUY,6.00,10,-60.00",
            '2026-12-14,,CASH,,,"100.00"',
        ),
        "strategy_1853536_holdings.csv": _csv(
            "Ticker,Shares,Current Price,Value",
            "AAA,6.0,10.00,60.00",
            "BBB,1.0,5.00,5.00",
        ),
    }


def _schwab() -> Files:
    total = {"accountValue": 7.0, "cashInvestments": 7.0, "marketValue": 0}
    page = lambda amount, mark: json.dumps(  # noqa: E731
        {"bookmark": mark, "brokerageTransactions": [{"amount": amount}]}
    )
    return {
        "holdings.v2.json": json.dumps(
            {"accounts": [{"totals": total}], "accountTotals": {"accountValue": 7.0}, "priceDate": CUT}
        ),
        "balances.historical/account-1825d6880d891d57.json": json.dumps(
            {"histories": {_us(d): {"AccountValue": 7.0} for d in DAYS}}
        ),
        "pages/account-1825d6880d891d57/0000.json": page("$10.00", "more"),
        "pages/account-1825d6880d891d57/0001.json": page("-$3.00", ""),
    }  # fmt: skip


def _quantbase() -> Files:
    return {
        "dashboard_Volatis_Strategy_pricehistory.csv": _csv(
            "time,value,cost_basis,profit_loss", *(f"{_us(d)},110,100,0.1" for d in DAYS)
        ),
        "dashboard_Volatis_Strategy_holdings.csv": _csv(
            "symbol,quantity,value,latest_price,percentage", "$USD,10,10,1,10", "SH,9,90,10,90"
        ),
        "account_activity.csv": _csv(
            "activity_type,symbol,quantity,filled_at", "order,SH,12,x", "order,SH,-3,x", "order,SH,5,"
        ),
        "volatis_strategy_rebalance_history.csv": _csv(
            "date,symbol,proportion", "2026-12-04,SH,0.5", "2026-12-04,SHV,0.5"
        ),
    }  # fmt: skip


def _matrixport() -> Files:
    return {
        "nav_daily.csv": _csv("day_timestamp_chicago,nav", *(f"{d},2" for d in DAYS)),
        "daily_holdings.csv": _csv(
            "utc_date,chicago_date_at_utc_midnight,share,nav,native_value", *(f"{d},{d},5,2,10" for d in DAYS)
        ),
        "holdings.csv": _csv("shares", "5"),
        "subscription_details.csv": _csv("subscription_share,redemption_share", "6,1"),
    }  # fmt: skip


def _turingtrader() -> Files:
    chart = [[d.strftime("%m/%d/%Y"), 100.0, 1.0] for d in DAYS]
    return {
        "tt-hokey-pokey__performance-chart.json": json.dumps({"labels": [], "data": chart}),
        "tt-hokey-pokey__holdings-history.json": json.dumps([["Date", "Allocation"], ["12/16/2026", "A=60%, B=40%"]]),
        "tt-hokey-pokey__portfolio-holdings.json": json.dumps([["Symbol", "Name", "Allocation"], ["A", "a", "100%"], ["B", "b", "---"]]),
    }  # fmt: skip


def _yahoo() -> Files:
    bars = [{"Ticker": "BIL", "Date": str(d), "Low": 9, "High": 11, "Close": 10} for d in DAYS]  # fmt: skip
    return {
        "yahoo-style-bil-history.json": json.dumps({"tickers": ["BIL"], "rows": bars})
    }


def _french() -> Files:
    rows = [{"period": f"{d:%Y%m%d}", "Mkt-RF": 0.1} for d in DAYS]
    return {
        "Europe_5_Factors_Daily_CSV.json": json.dumps({"sections": [{"rows": rows}]})
    }


def _ibkr() -> Files:
    text = (
        '<r><EquitySummaryByReportDateInBase accountId="A" reportDate="{0:%Y%m%d}" total="5"/>'
        '<ChangeInNAV accountId="A" toDate="{0:%Y%m%d}" endingValue="5"/></r>'
    )
    return {f"flex-{i}/statement.xml": text.format(d) for i, d in enumerate(DAYS)}


def _john_hancock() -> Files:
    return {
        "account_overview.txt": _csv(
            "Account Overview as of 12/18/2026",
            "$100.00",
            "Total Account Balance",
            "Investment Option",
            "500 Index Fund",
            "$10.00",
            "Brokerage Account",
            "$90.00",
            "Total",
            "$100.00",
        )
    }


def _grizzly() -> Files:
    head = "Date (ET),Action,SPX,Prev Price,Profit / Loss,PnL %,Model,Buy & Hold"
    trades = (
        "2026-12-01 09:00 ET,Buy,100,,,,1000,1000",
        "2026-12-02 09:00 ET,Sell,110,100,100,10,1100,1100",
        "2026-12-03 09:00 ET,Rebuy,105,110,,,1100,1050",
        "2026-12-04 09:00 ET,Sell,105,105,0,0,1100,1050",
    )
    return {
        "x-live.body": _csv(head, *trades),
        "x-blended.body": _csv(head, *trades),
    }


def _composer() -> Files:
    text = "Individual\n$12.00\nAvailable Cash\n$2.00\nBuy\n(-$1.00)\n$9.00\n$10.00\n"
    return {"portfolio.txt": text, "documents_2026.txt": "Nov 2026"}


def _cash() -> Files:
    text = "Account Value\n$9.00\nCash & Cash Investments\n$4.00\nMarket Value\n$5.00\n"
    return {"schwab-balances-1.txt": text}


def _prices() -> Files:
    text = _csv("symbol,date,close", *(f"SHV,{d},1" for d in DAYS))
    return {"prices-a.csv": text, "prices-b.csv": text}


GOOD: dict[str, Callable[[], Files]] = {
    "p123_model_live": _p123,
    "schwab_balances_nav": _schwab,
    "schwab_daily_cash": _cash,
    "vtma_volatis_robuxio_models": _quantbase,
    "matrixport_margin": _matrixport,
    "tt_qsi_series": _turingtrader,
    "yahoo_market_data": _yahoo,
    "french_factors": _french,
    "ibkr_flex_history": _ibkr,
    "composer_balance": _composer,
    "john_hancock_nav": _john_hancock,
    "grizzlybulls_signals": _grizzly,
    "governed_price_tqqq_shv": _prices,
}


def _without(row: str) -> Callable[[str], str]:
    return lambda text: "\n".join(x for x in text.splitlines() if row not in x)


def _swap(old: str, new: str) -> Callable[[str], str]:
    return lambda text: text.replace(old, new, 1)


def _pop(*keys: Any) -> Callable[[str], str]:
    def edit(text: str) -> str:
        doc = node = json.loads(text)
        for k in keys[:-1]:
            node = node[k]
        node.pop(keys[-1])
        return json.dumps(doc)

    return edit


BROKEN: list[tuple[str, str, Callable[[str], str] | None, str, str]] = [
    # source, file edited (None deletes it), edit, item that must fail, code
    ("p123_model_live", "strategy_1853536_perf.csv", _without("2026-12-16"), "p123_1853536_returns", "DAYS_MISSING"),
    ("p123_model_live", "strategy_1853536_perf.csv", _swap('"60.00"', '"61.00"'), "p123_1853536_returns", "EQUITY_IS_NOT_CASH_PLUS_POSITIONS"),
    ("p123_model_live", "strategy_1853536_transactions.csv", _without("BUY,6.00"), "p123_1853536_trades", "TRADES_DO_NOT_SUM_TO_CASH"),
    ("p123_model_live", "strategy_1853536_transactions.csv", _without("BBB"), "p123_1853536_holdings", "SHARES_DIFFER_FROM_TRADES"),
    ("schwab_balances_nav", "pages/account-1825d6880d891d57/0001.json", None, "schwab_1825d6880d891d57_trades", "PAGE_MISSING"),
    ("schwab_balances_nav", "pages/account-1825d6880d891d57/0001.json", _swap("-$3", "-$2"), "schwab_1825d6880d891d57_trades", "TRADES_DO_NOT_SUM_TO_CASH"),
    ("schwab_balances_nav", "holdings.v2.json", _pop("accounts", 0), "schwab_holdings", "ACCOUNTS_DO_NOT_SUM_TO_TOTAL"),
    ("schwab_balances_nav", "balances.historical/account-1825d6880d891d57.json", _pop("histories", "12/16/2026"), "schwab_1825d6880d891d57_nav", "DAYS_MISSING"),
    ("schwab_daily_cash", "schwab-balances-1.txt", _swap("$4.00", "$3.00"), "schwab_cash_balances", "VALUE_IS_NOT_CASH_PLUS_POSITIONS"),
    ("vtma_volatis_robuxio_models", "account_activity.csv", _without("-3"), "quantbase_activity", "SHARES_DIFFER_FROM_TRADES"),
    ("vtma_volatis_robuxio_models", "dashboard_Volatis_Strategy_pricehistory.csv", _without("12/16"), "quantbase_volatis_returns", "DAYS_MISSING"),
    ("matrixport_margin", "daily_holdings.csv", _without("2026-12-16"), "matrixport_daily_holdings", "DAYS_MISSING"),
    ("matrixport_margin", "subscription_details.csv", _swap("6,1", "6,0"), "matrixport_subscriptions", "SHARES_DIFFER_FROM_TRADES"),
    ("tt_qsi_series", "tt-hokey-pokey__performance-chart.json", _pop("data", 2), "tt_hokey_pokey_returns", "DAYS_MISSING"),
    ("tt_qsi_series", "tt-hokey-pokey__portfolio-holdings.json", _swap("100%", "---"), "tt_hokey_pokey_holdings", "WEIGHTS_DO_NOT_SUM_TO_ONE"),
    ("yahoo_market_data", "yahoo-style-bil-history.json", _pop("rows", 2), "yahoo_style_bil", "DAYS_MISSING"),
    ("yahoo_market_data", "yahoo-style-bil-history.json", _swap('"Close": 10', '"Close": 99'), "yahoo_style_bil", "BAD_PRICE_BAR"),
    ("french_factors", "Europe_5_Factors_Daily_CSV.json", _swap("0.1", "-99.99"), "french_europe_factors", "NOT_A_NUMBER"),
    ("ibkr_flex_history", "flex-2/statement.xml", None, "ibkr_flex_statement", "DAYS_MISSING"),
    ("ibkr_flex_history", "flex-4/statement.xml", _swap('endingValue="5"', 'endingValue="6"'), "ibkr_flex_statement", "NAV_DOES_NOT_TIE"),
    ("john_hancock_nav", "account_overview.txt", _swap("$10.00", "$11.00"), "john_hancock_balance", "INVESTMENTS_DO_NOT_SUM_TO_BALANCE"),
    ("grizzlybulls_signals", "x-live.body", _without("2026-12-04"), "grizzlybulls_blended", "FILES_END_ON_DIFFERENT_TRADES"),
    ("composer_balance", "portfolio.txt", _swap("$2.00", "$3.00"), "composer_portfolio", "VALUE_IS_NOT_CASH_PLUS_POSITIONS"),
    ("governed_price_tqqq_shv", "prices-b.csv", _swap("14,1", "14,2"), "governed_prices_a", "TWO_PULLS_DIFFER"),
    ("tt_qsi_series", "tt-hokey-pokey__holdings-history.json", lambda _t: "<html>", "tt_hokey_pokey_trades", "UNREADABLE"),
]  # fmt: skip


def _gaps(root: Path, sid: str, files: Files) -> dict[str, str]:
    run = root / sid / "run1"
    for name, text in files.items():
        path = run / "raw" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    cp.hash_files(run, run / cp.MANIFEST_NAME, source_id=sid, captured_on="2026-12-21", tool="synthetic")  # fmt: skip
    gaps = cp.item_gaps(SOURCES[sid], pins={}, evidence_root=root, cutoff=CUT)
    return {item.item_id: reason for item, reason, _end in gaps}


@pytest.mark.parametrize("sid", GOOD)
def test_a_good_capture_passes(tmp_path: Path, sid: str) -> None:
    # items these few files do not cover stay missing; none of the captured ones is refused
    assert set(_gaps(tmp_path, sid, GOOD[sid]()).values()) <= {"ITEM_MISSING"}


@pytest.mark.parametrize("sid,name,edit,item,code", BROKEN)
def test_one_lost_or_wrong_thing_refuses_the_item(
    tmp_path: Path, sid: str, name: str, edit: Any, item: str, code: str
) -> None:
    files = GOOD[sid]()
    text = files.pop(name)
    if edit is not None:
        files[name] = edit(text)
        assert files[name] != text
    assert _gaps(tmp_path, sid, files)[item] == f"ITEM_NUMBERS_{code}"


@pytest.mark.parametrize(
    ("day", "code"),
    [("12/17/2026", "ITEM_STALE"), ("12/21/2026", "ITEM_AFTER_CUTOFF")],
)
def test_the_john_hancock_page_must_be_the_cutoff_day(
    tmp_path: Path, day: str, code: str
) -> None:
    text = _john_hancock()["account_overview.txt"].replace("12/18/2026", day)
    gaps = _gaps(tmp_path, "john_hancock_nav", {"account_overview.txt": text})
    assert gaps["john_hancock_balance"] == code


def test_only_the_french_factors_and_the_statement_history_may_lag() -> None:
    lagging = {i.item_id for s in SOURCES.values() for i in s.items if i.max_lag_days}
    assert lagging == {"john_hancock_statement"}


def test_every_source_has_a_numbers_check() -> None:
    from tools.capture_stages.item_numbers import CHECKS

    assert set(CHECKS) == set(SOURCES)


def test_record_holds_the_login_until_the_numbers_close(tmp_path, capsys) -> None:
    def capture(run: str, files: Files) -> int:
        for name, text in files.items():
            path = tmp_path / "composer_balance" / run / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        day = date.today().isoformat()
        argv = ["--record", str(tmp_path / "composer_balance" / run), "--source"]
        return cr.main([*argv, "composer_balance", "--cutoff", day])

    bad = {**_composer(), "portfolio.txt": _composer()["portfolio.txt"][:40]}
    assert capture("run1", bad) == 1
    out = capsys.readouterr().out
    assert "ITEM_NUMBERS_BALANCE_NOT_ON_PAGE" in out and "KEEP COMPOSER OPEN" in out
    assert capture("run2", _composer()) == 0
    assert "RELEASE COMPOSER" in capsys.readouterr().out


def test_a_missing_hand_export_stops_the_refresh_by_name() -> None:
    row = {
        "login": "-", "source": "tt_qsi_series", "item": "qsi_subscription_archive", "reason": "ITEM_MISSING",
        "status": "NO_CAPTURE_TOOL", "as_of": "", "owner_step": "download the archive",
    }  # fmt: skip
    assert cr.exit_code([row]) == 3
    assert cr.verdict([row]).startswith(
        "CANNOT PROCEED: qsi_subscription_archive is missing. download the archive"
    )
