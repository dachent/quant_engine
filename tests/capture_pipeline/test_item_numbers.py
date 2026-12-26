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
    group = {"holdingsRows": [{"marketValue": {"val": 7.0}}]}
    page = lambda amount, mark: json.dumps(  # noqa: E731
        {
            "bookmark": mark,
            "toDate": "12/18/2026",
            "brokerageTransactions": [{"amount": amount}],
        }
    )
    return {
        "holdings.v2.json": json.dumps(
            {"accounts": [{"totals": total, "groupedPositions": [group]}], "accountTotals": {"accountValue": 7.0}, "priceDate": CUT}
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
            "activity_type,symbol,quantity,filled_at", "order,SH,12,x", "order,SH,-3,x", "order,SH,5,",
            "order,GLD,2,x", "order,GLD,-2,x",
        ),
        "volatis_strategy_rebalance_history.csv": _csv(
            "date,symbol,proportion", "2026-12-01,SHV,1", "2026-12-04,SH,1"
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
        '<r><FlexStatement><EquitySummaryByReportDateInBase accountId="A" reportDate="{0:%Y%m%d}" total="5" stock="4"/>'
        '<OpenPosition positionValue="2" fxRateToBase="2" levelOfDetail="SUMMARY"/>'
        '<ChangeInNAV accountId="A" toDate="{0:%Y%m%d}" startingValue="5" endingValue="5"/></FlexStatement></r>'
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
    text = "Individual\n$12.00\nAvailable Cash\n$2.00\nBuy\n(-$1.00)\n$9.00\n$10.00\nNov 20, 2026\n→\nDec 18, 2026\n"
    return {"portfolio.txt": text, "documents_2026.txt": "Nov 2026"}


def _cash() -> Files:
    text = "Account Value\n$9.00\nCash & Cash Investments\n$4.00\nMarket Value\n$5.00\n"
    text += "11:29:54 PM ET, 12/20/2026\nAccount ending in "
    return {f"schwab-balances-{i}.txt": f"{text}{i}{i}{i}\n" for i in range(1, 9)}


def _prices() -> Files:
    text = _csv(
        "symbol,date,close", *(f"{s},{d},1" for s in ("SHV", "TQQQ") for d in DAYS)
    )
    return {"prices-a.csv": text, "prices-b.csv": text}


def _eurusd() -> Files:
    text = _csv("symbol,date,close", *(f"EURUSD=X,{d},1.1000" for d in DAYS))
    bars = {"timestamp": [0] * 5, "indicators": {"quote": [{"close": [1.1] * 5}]}}
    raw = json.dumps({"chart": {"result": [bars]}})
    return {"prices-a.csv": text, "prices-b.csv": text, "raw-a-EURUSD=X.json": raw}


def _robuxio() -> Files:
    rows = [{"date": str(d), "Robuxio High Vol": 1.5} for d in DAYS]
    doc = {"performance": {"cumulative": rows}}
    return {"api_benchmarks_robuxio__period-all.json": json.dumps(doc)}


def _eu_model() -> Files:
    day = "12/18/2026"

    def trade(i: int, kind: str, shares: int, uid: int = 7) -> dict[str, Any]:
        return {"transId": i, "mktUid": uid, "type": kind, "shares": shares}

    page = lambda *rows: json.dumps({"total": 5, "list": rows})  # noqa: E731
    split = trade(4, "BUY", 25, 8), trade(5, "SELL", 250, 8)  # 1:10, no row of its own
    curve = {
        "date": "2026-12-16",
        "dateLast": CUT,
        "data": [[0, 1.0], [1, 1.1], [1, 1.2]],
    }
    return {
        "r2g_1764562_dm_true.json": json.dumps({"endDt": day, "lastRebal": day, "liquidationValue": 1200.0}),
        "r2g_1764562_perf-full.json": json.dumps({"perfData": curve}),
        "r2g_1764562_holdings.json": json.dumps({"lastRebalance": day, "holdings": [{"mktUid": 7, "shares": 6, "priceClose": 2, "mktVal": 12}]}),
        "r2g_1764562_transactions_page_0000.json": page(trade(1, "BUY", 5), trade(2, "BUY", 3)),
        "r2g_1764562_transactions_page_0001.json": page(trade(3, "SELL", 2), *split),
    }  # fmt: skip


def _ai_factor() -> Files:
    stem = "strategy_1913284_app_investment_"
    curve = {
        "date": "2026-12-16",
        "dateLast": CUT,
        "data": [[0, 1.0], [1, 1.1], [1, 1.2]],
    }
    held = {
        "positions": [
            {"ticker": "AAA:USA", "shares": 4.4, "currentPrice": 10.0, "value": 44.0}
        ]
    }
    return {
        f"{stem}perfdata_init.json": json.dumps(curve),
        f"{stem}resource.json": json.dumps({"posCnt": 1, "stats": {"mktVal": 44.0}}),
        f"{stem}holdings.json": json.dumps(held),
        f"{stem}trans.csv": _csv(
            "Date,Type,Ticker,Name,Shares,Price,Commiss,Amount,Note",
            "2026-12-18,SPLIT,AAA,Name,-39.6,,,,Split 0.1 for 1",
            "2026-12-17,SELL,AAA,Name,-6.0,1,0,6,REBAL",
            "2026-12-16,BUY,AAA,Name,50.0,1,0,-50,NEW",
            "2026-12-16,DIV,AAA,Name,,,,5,",
        ),
    }  # fmt: skip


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
    "governed_price_eurusd": _eurusd,
    "robuxio_track_record": _robuxio,
}
MORE = {"eu_model": _eu_model, "ai_factor": _ai_factor}  # P123 files that are not books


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
    ("p123_model_live", "strategy_1853536_holdings.csv", _without("BBB"), "p123_1853536_holdings", "POSITION_MISSING"),
    ("schwab_balances_nav", "holdings.v2.json", _swap('"val": 7.0', '"val": 6.0'), "schwab_holdings", "POSITION_MISSING"),
    ("schwab_daily_cash", "schwab-balances-8.txt", None, "schwab_cash_balances", "ACCOUNT_PAGE_MISSING"),
    ("vtma_volatis_robuxio_models", "account_activity.csv", _without("GLD,-2"), "quantbase_activity", "SHARES_DIFFER_FROM_TRADES"),
    ("vtma_volatis_robuxio_models", "volatis_strategy_rebalance_history.csv", _without("SH,1"), "quantbase_volatis_rebalances", "HOLDINGS_DIFFER_FROM_LAST_REBALANCE"),
    ("matrixport_margin", "nav_daily.csv", _without("2026-12-16"), "matrixport_nav", "DAYS_MISSING"),
    ("ibkr_flex_history", "flex-2/statement.xml", _swap('startingValue="5"', 'startingValue="4"'), "ibkr_flex_statement", "NAV_DOES_NOT_CHAIN"),
    ("ibkr_flex_history", "flex-2/statement.xml", _swap("OpenPosition", "ClosedPosition"), "ibkr_flex_statement", "POSITION_MISSING"),
    ("governed_price_tqqq_shv", "prices-b.csv", _without("TQQQ"), "governed_prices_a", "TWO_PULLS_DIFFER"),
    ("governed_price_eurusd", "raw-a-EURUSD=X.json", _swap("1.1", "1.2"), "governed_eurusd_chart", "TWO_PULLS_DIFFER"),
    ("robuxio_track_record", "api_benchmarks_robuxio__period-all.json", _pop("performance", "cumulative", 2), "robuxio_high_vol", "DAYS_MISSING"),
    ("eu_model", "r2g_1764562_transactions_page_0001.json", None, "p123_1764562_trades", "PAGE_MISSING"),
    ("eu_model", "r2g_1764562_transactions_page_0001.json", _swap('"shares": 2', '"shares": 1'), "p123_1764562_trades", "SHARES_DIFFER_FROM_TRADES"),
    ("eu_model", "r2g_1764562_transactions_page_0001.json", _swap('"shares": 250', '"shares": 20'), "p123_1764562_trades", "POSITION_MISSING"),
    ("eu_model", "r2g_1764562_holdings.json", _swap("12/18", "12/14"), "p123_1764562_holdings", "HOLDINGS_OLDER_THAN_THE_MODEL"),
    ("eu_model", "r2g_1764562_perf-full.json", _swap("1.2", "1.3"), "p123_1764562_returns", "CURVE_DOES_NOT_END_ON_THE_MODEL_VALUE"),
    ("ai_factor", "strategy_1913284_app_investment_holdings.json", _swap('"value": 44.0', '"value": 44.03'), "p123_1913284_account", "VALUE_IS_NOT_CASH_PLUS_POSITIONS"),
    ("ai_factor", "strategy_1913284_app_investment_trans.csv", _without("SELL"), "p123_1913284_trades", "SHARES_DIFFER_FROM_TRADES"),
    ("ai_factor", "strategy_1913284_app_investment_trans.csv", _without("SPLIT"), "p123_1913284_trades", "SHARES_DIFFER_FROM_TRADES"),
    ("ai_factor", "strategy_1913284_app_investment_trans.csv", lambda t: t + "2026-12-16,BUY,BBB,Name,9.0,1,0,-9,NEW\n", "p123_1913284_trades", "SHARES_DIFFER_FROM_TRADES"),
    ("tt_qsi_series", "tt-hokey-pokey__holdings-history.json", lambda _t: "<html>", "tt_hokey_pokey_trades", "UNREADABLE"),
]  # fmt: skip


def _gaps(root: Path, sid: str, files: Files) -> dict[str, str]:
    sid = "p123_model_live" if sid in MORE else sid
    run = root / sid / "run1"
    for name, text in files.items():
        path = run / "raw" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    cp.hash_files(run, run / cp.MANIFEST_NAME, source_id=sid, captured_on="2026-12-21", tool="synthetic")  # fmt: skip
    gaps = cp.item_gaps(SOURCES[sid], pins={}, evidence_root=root, cutoff=CUT)
    return {item.item_id: reason for item, reason, _end in gaps}


@pytest.mark.parametrize("sid", [*GOOD, *MORE])
def test_a_good_capture_passes(tmp_path: Path, sid: str) -> None:
    # items these few files do not cover stay missing; none of the captured ones is refused
    files = {**GOOD, **MORE}[sid]()
    gaps = set(_gaps(tmp_path, sid, files).values())
    assert gaps <= {"ITEM_MISSING"}


@pytest.mark.parametrize("sid,name,edit,item,code", BROKEN)
def test_one_lost_or_wrong_thing_refuses_the_item(
    tmp_path: Path, sid: str, name: str, edit: Any, item: str, code: str
) -> None:
    files = {**GOOD, **MORE}[sid]()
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
        day = CUT
        argv = ["--record", str(tmp_path / "composer_balance" / run), "--source"]
        return cr.main([*argv, "composer_balance", "--cutoff", day])

    bad = {
        **_composer(),
        "portfolio.txt": _composer()["portfolio.txt"].replace("Individual", "x"),
    }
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


def test_an_undated_file_needs_its_dated_sibling_from_the_same_run(tmp_path) -> None:
    files = _composer()
    documents = {"documents_2026.txt": files.pop("documents_2026.txt")}
    assert _gaps(tmp_path, "composer_balance", documents)["composer_documents"] == (
        "ITEM_NO_DATE"
    )


def test_only_the_french_factors_may_be_dated_by_the_capture_day() -> None:
    undated = {
        s.source_id
        for s in SOURCES.values()
        for i in s.items
        if i.rule in ("CAPTURED", "ENDED") and not (i.field or i.dated_by)
    }
    assert undated == {"french_factors"}


def test_ibkr_statements_must_start_at_the_last_release(tmp_path, capsys) -> None:
    run = tmp_path / "ibkr_flex_history" / "run1"
    for name, text in _ibkr().items():
        (run / name).parent.mkdir(parents=True)
        (run / name).write_text(text, encoding="utf-8")
    argv = ["--record", str(run), "--source", "ibkr_flex_history", "--cutoff", CUT]
    with pytest.raises(SystemExit):
        cr.main(argv)
    assert cr.main([*argv, "--since", "2026-12-11"]) == 1
    assert "ITEM_STARTS_LATE" in capsys.readouterr().out


def test_a_summary_page_cut_short_is_refused(tmp_path: Path) -> None:
    page = "<html>Quick Stats as of 12/18/2026<tr><tr></html>\n"
    name = "book_1853536_port_summary.html"
    item = "p123_1853536_dated_holdings"
    assert item not in _gaps(tmp_path / "whole", "p123_model_live", {name: page})
    cut = _gaps(tmp_path / "cut", "p123_model_live", {name: page[:-9]})
    assert cut[item] == "ITEM_NUMBERS_PAGE_CUT_SHORT"
