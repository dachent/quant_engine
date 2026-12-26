"""Numbers check of one captured item: does the file agree with itself and with the files captured beside it?

``capture_pipeline.item_gaps`` counts a file only when ``problem`` returns None, so a cut-off, half-loaded or edited
download is "missing" while the login is still open. Every rule was run on the 2026-12-18 refresh's own downloads.
Codes only, never a value. What each provider must pass is listed in ``docs/provider-capture-runbook.md``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
import csv
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any
import xml.etree.ElementTree as ET

from quant_engine.core import is_nyse_trading_day

try:
    from tools import capture_pipeline as cp
    from tools.capture_stages import adapters, statement_browser as sb
except ImportError:  # pragma: no cover - a script in tools/ imported it
    if not TYPE_CHECKING:  # one name per module for mypy
        import capture_pipeline as cp
        from capture_stages import adapters, statement_browser as sb

LOOKBACK = timedelta(days=365)  # older days were checked by the refresh that added them
SCHWAB_ACCOUNTS = 8  # one Balances page each
CASH_TOL = 1.0  # P123 rounds every trade to the cent; the largest real gap was 0.30


class Bad(Exception):
    """The file fails; the message is a stable code."""


def _need(ok: bool, code: str) -> None:
    if not ok:
        raise Bad(code)


def _n(value: Any) -> float:
    text = str(value if value is not None else "").replace(",", "").replace("$", "")
    out = float(text.rstrip("%") or 0)
    _need(math.isfinite(out), "NOT_A_NUMBER")
    return out


def _rows(path: Path) -> list[dict[str, str]]:
    _need(path.is_file(), "SIBLING_FILE_MISSING")
    return list(csv.DictReader(path.read_text(encoding="utf-8-sig").splitlines()))


def _json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _trading_days(days: Iterable[date], *, foreign: bool = False) -> None:
    """Every NYSE day of the last year is there. A foreign listing keeps its own holidays: no hole over a week."""
    have = set(days)
    _need(bool(have), "NO_ROWS")
    last = max(have)
    day = max(min(have), last - LOOKBACK)
    if foreign:
        seen = sorted(d for d in have if d >= day)
        gaps = (b - a for a, b in zip(seen, seen[1:], strict=False))
        _need(all(g.days <= 7 for g in gaps), "DAYS_MISSING")
        return
    while day < last:
        _need(day in have or not is_nyse_trading_day(day), "DAYS_MISSING")
        day += timedelta(days=1)


def _every_day(days: list[date]) -> None:
    _need(bool(days), "NO_ROWS")
    span = (max(days) - min(days)).days + 1
    _need(len(set(days)) == len(days) == span, "DAYS_MISSING")


def _p123(path: Path, root: Path, kind: str) -> None:
    if not (m := re.fullmatch(r"(strategy_\d+)_(perf|transactions|holdings)\.csv", path.name)):  # fmt: skip
        return _p123_other(path)
    perf, trades, held = (
        _rows(path.with_name(f"{m[1]}_{k}.csv"))
        for k in ("perf", "transactions", "holdings")
    )
    _need(bool(perf), "NO_ROWS")
    if m[2] == "perf":
        days = [date.fromisoformat(r["Date"]) for r in perf]
        _need(len(set(days)) == len(days), "DUPLICATE_DAYS")
        _trading_days(days)
        for r in perf:
            parts = ("Cash", "Long MktVal", "Short MktVal", "Hedge MktVal")
            gap = sum(_n(r[k]) for k in parts) - _n(r["Total Equity"])
            _need(abs(gap) <= 0.03, "EQUITY_IS_NOT_CASH_PLUS_POSITIONS")
        return None
    last = perf[-1]
    if m[2] == "transactions":
        _need(bool(trades), "NO_ROWS")
        cash = sum(_n(r["Amount"]) for r in trades if r["Date"] <= last["Date"])
        gap = cash - _n(last["Accrued Dividends"]) - _n(last["Cash"])
        _need(abs(gap) <= CASH_TOL, "TRADES_DO_NOT_SUM_TO_CASH")
        return None
    _need(bool(held) or _n(last["# Positions"]) == 0, "NO_ROWS")
    split = {r["Symbol"] for r in trades if r["Type"] == "SPLIT"}
    sign = {"BUY": 1, "COVER": 1, "SELL": -1, "SHORT": -1}
    traded: Counter[str] = Counter()
    for r in trades:
        traded[r["Symbol"]] += sign.get(r["Type"], 0) * abs(_n(r["Shares"]))  # type: ignore[assignment]
    for r in held:
        shares = _n(r["Shares"])
        gap = shares * _n(r["Current Price"]) - _n(r["Value"])
        _need(abs(gap) <= abs(shares) * 0.0051 + 1, "VALUE_IS_NOT_SHARES_X_PRICE")
        if r["Ticker"] not in split:
            _need(abs(shares - traded[r["Ticker"]]) <= 0.51, "SHARES_DIFFER_FROM_TRADES")  # fmt: skip
    listed = split | {r["Ticker"] for r in held}
    _need(all(abs(n) <= 0.51 for t, n in traded.items() if t not in listed), "POSITION_MISSING")  # fmt: skip
    return None


def _beside(path: Path, part: str) -> Any:
    stem = path.name.partition("_app_investment_")[0]
    return _json(path.with_name(f"{stem}_app_investment_{part}.json"))


def _p123_other(path: Path) -> None:
    if path.suffix == ".html":
        text = path.read_text(encoding="utf-8", errors="replace")
        _need(text.count("<tr") > 1, "NO_ROWS")
        _need(text.rstrip().endswith("</html>"), "PAGE_CUT_SHORT")
        return
    if path.name.endswith("_app_investment_trans.csv"):
        trades = _rows(path)
        _need(bool(trades), "NO_ROWS")
        held = _beside(path, "holdings")["positions"]
        net: Counter[str] = Counter()
        for r in trades:
            if r["Type"].upper() in (
                "BUY",
                "SELL",
                "SPLIT",
            ):  # signed; a split row is the change
                net[r["Ticker"]] += _n(r["Shares"])  # type: ignore[assignment]
        for r in held:  # holdings say AKO.B:USA, trades AKO.B
            net[r["ticker"].partition(":")[0]] -= r["shares"]
        _need(all(abs(n) <= 0.51 for n in net.values()), "SHARES_DIFFER_FROM_TRADES")
        return
    doc = _json(path)
    _need(bool(doc), "NO_ROWS")
    if m := re.fullmatch(r"(.*_page_)(\d+)\.json", path.name):
        pages = sorted(int(p.stem.rsplit("_", 1)[1]) for p in path.parent.glob(f"{m[1]}*.json"))  # fmt: skip
        _need(pages[0] <= 1 and pages == list(range(pages[0], pages[-1] + 1)), "PAGE_MISSING")  # fmt: skip
        ledger = {
            r["transId"]: r
            for p in path.parent.glob(f"{m[1]}*.json")
            for r in _json(p)["list"]
        }
        _need(len(ledger) == doc["total"], "PAGE_MISSING")  # the site states the total
        owned: Counter[int] = Counter()
        for r in ledger.values():
            owned[r["mktUid"]] += {"BUY": 1, "SELL": -1}.get(r["type"].upper(), 0) * abs(r["shares"])  # fmt: skip
        held = _json(path.with_name(m[1].replace("_transactions_page_", "_holdings") + ".json"))["holdings"]  # fmt: skip
        _need(all(abs(owned.pop(r["mktUid"], 0) - r["shares"]) <= 0.51 for r in held), "SHARES_DIFFER_FROM_TRADES")  # fmt: skip
        # split and bonus shares have no row, so a closed ticker may show more sold than bought, never less
        _need(all(n <= 0.51 for n in owned.values()), "POSITION_MISSING")
        return
    if not isinstance(doc, dict):
        return
    if path.name.startswith("r2g_") and "_dm_true" not in path.name:
        model = _json(next(path.parent.glob("r2g_*_dm_true.json")))
        if "perfData" in doc:
            curve = [r[1] for r in doc["perfData"]["data"] if r[1] is not None]
            _need(abs(curve[-1] * 1000 - model["liquidationValue"]) <= 0.1, "CURVE_DOES_NOT_END_ON_THE_MODEL_VALUE")  # fmt: skip
        else:
            _need(doc["lastRebalance"] == model["lastRebal"], "HOLDINGS_OLDER_THAN_THE_MODEL")  # fmt: skip
    if path.name.endswith("_app_investment_resource.json"):
        held = _beside(path, "holdings")["positions"]
        _need(len(held) == doc["posCnt"], "POSITION_MISSING")
        gap = sum(r["value"] for r in held) - doc["stats"]["mktVal"]
        _need(abs(gap) <= 0.01 * (len(held) + 1), "VALUE_IS_NOT_CASH_PLUS_POSITIONS")
    chart = doc.get("perfData", doc)
    if isinstance(chart, dict) and "dateLast" in chart:
        # rows carry the days since the row before, so a dropped row moves the end date
        end = date.fromisoformat(chart["date"]) + timedelta(days=sum(r[0] for r in chart["data"]))  # fmt: skip
        _need(end.isoformat() == chart["dateLast"], "ROWS_DO_NOT_REACH_THE_STATED_END")
    if "holdings" in path.name:
        held = doc.get("holdings", doc.get("positions"))
        _need(bool(held), "NO_ROWS")
        for r in held or []:
            price = r["priceClose"] if "priceClose" in r else r["currentPrice"]
            value = r["mktVal"] if "mktVal" in r else r["value"]
            _need(abs(r["shares"] * price - value) <= max(0.01, abs(value) * 1e-3), "VALUE_IS_NOT_SHARES_X_PRICE")  # fmt: skip


def _schwab(path: Path, root: Path, kind: str) -> None:
    if path.parent.name == "balances.historical":
        hist = _json(path)["histories"]
        _every_day([datetime.strptime(d, "%m/%d/%Y").date() for d in hist])
        _need(all(r["AccountValue"] is not None for r in hist.values()), "NOT_A_NUMBER")
        return
    boards = [path] if kind == "holdings" else sorted(root.rglob("holdings.v2.json"))
    _need(bool(boards), "SIBLING_FILE_MISSING")
    doc = _json(boards[-1])
    totals = [a["totals"] for a in doc["accounts"]]
    if kind == "holdings":
        gap = sum(t["accountValue"] for t in totals) - doc["accountTotals"]["accountValue"]  # fmt: skip
        _need(abs(gap) <= 0.01, "ACCOUNTS_DO_NOT_SUM_TO_TOTAL")
        for t in totals:
            gap = t.get("marketValue", 0) + t["cashInvestments"] - t["accountValue"]
            _need(abs(gap) <= 0.01, "VALUE_IS_NOT_CASH_PLUS_POSITIONS")
        for a in doc["accounts"]:
            rows = [r for g in a["groupedPositions"] for r in g["holdingsRows"]]
            gap = sum(_n(r["marketValue"]["val"]) for r in rows) - a["totals"]["accountValue"]  # fmt: skip
            _need(abs(gap) <= 0.01, "POSITION_MISSING")
        return
    files = sorted(path.parent.glob("[0-9][0-9][0-9][0-9].json"))
    _need([int(f.stem) for f in files] == list(range(len(files))), "PAGE_MISSING")
    pages = [_json(f) for f in files]
    _need(not pages[-1]["bookmark"] and all(p["bookmark"] for p in pages[:-1]), "PAGE_MISSING")  # fmt: skip
    _need(len({len(p["brokerageTransactions"]) for p in pages[:-1]}) <= 1, "ROW_MISSING")  # full pages  # fmt: skip
    # shortcut: true while an account's whole life is inside Schwab's four-year window (all are, until 2028-02)
    cash = sum(_n(r["amount"]) for p in pages for r in p["brokerageTransactions"])
    _need(any(abs(cash - t["cashInvestments"]) <= 0.01 for t in totals), "TRADES_DO_NOT_SUM_TO_CASH")  # fmt: skip


def _schwab_cash(path: Path, root: Path, kind: str) -> None:
    seen = set()
    for page in root.rglob("schwab-balances-*.txt"):  # one bad page fails the item
        text = page.read_text(encoding="utf-8", errors="replace")
        found = []
        for label in ("Account Value", "Cash & Cash Investments", "Market Value"):
            m = re.search(rf"{label}\s+(-?\$[\d,]+\.\d\d)", text)
            _need(m is not None, "BALANCE_NOT_ON_PAGE")
            found.append(_n(m[1]))  # type: ignore[index]
        _need(abs(found[1] + found[2] - found[0]) <= 0.01, "VALUE_IS_NOT_CASH_PLUS_POSITIONS")  # fmt: skip
        if m := re.search(r"Account ending in ([\d ]+)", text):
            seen.add(m[1].strip())
    _need(len(seen) >= SCHWAB_ACCOUNTS, "ACCOUNT_PAGE_MISSING")


def _john_hancock(path: Path, root: Path, kind: str) -> None:
    if path.name == "account_overview.txt":
        text = path.read_text(encoding="utf-8", errors="replace")
        total = re.search(r"\$([\d,]+\.\d\d)\s+Total Account Balance", text)
        table = text.partition("Investment Option")[2].partition("Total")[0]
        parts = [_n(v) for v in re.findall(r"\$([\d,]+\.\d\d)", table)]
        _need(total is not None and bool(parts), "BALANCE_NOT_ON_PAGE")
        _need(
            abs(sum(parts) - _n(total[1])) < 0.005, "INVESTMENTS_DO_NOT_SUM_TO_BALANCE"
        )  # type: ignore[index]
        return
    quarters = [
        sb.parse_jh_statement(p.read_text(encoding="utf-8", errors="replace"))
        for p in path.parent.glob("stmt-*.txt")
    ]
    ok = cp.check_nav_identity(sb.jh_identity_rows(quarters), chain=False).ok
    _need(ok, "OPENING_PLUS_ACTIVITY_IS_NOT_CLOSING")
    # by date, not by value: John Hancock restates an opening now and then
    spans = sorted((q["start"], q["end"]) for q in quarters)
    _need(
        all(date.fromisoformat(b[0]) - date.fromisoformat(a[1]) == timedelta(days=1) for a, b in zip(spans, spans[1:], strict=False)),
        "QUARTER_MISSING",
    )  # fmt: skip


def _composer(path: Path, root: Path, kind: str) -> None:
    text = path.read_text(encoding="utf-8", errors="replace")
    if path.name != "portfolio.txt":
        _need(bool(re.search(r"\b20\d\d\b", text)), "NO_ROWS")
        return
    total = re.search(r"Individual\s+\$([\d,]+\.\d\d)", text)
    cash = re.search(r"Available Cash\s+\$([\d,]+\.\d\d)", text)
    parts = re.findall(r"\(-?\$[\d,.]+\)\s+\$[\d,]+\.\d\d\s+\$([\d,]+\.\d\d)", text)
    _need(total is not None and cash is not None and bool(parts), "BALANCE_NOT_ON_PAGE")
    gap = _n(cash[1]) + sum(map(_n, parts)) - _n(total[1])  # type: ignore[index]
    _need(abs(gap) <= 0.005 * (len(parts) + 2), "VALUE_IS_NOT_CASH_PLUS_POSITIONS")


def _ibkr(path: Path, root: Path, kind: str) -> None:
    """Every statement of the run: each account's daily total ties to its ChangeInNAV end, and no trading day is absent."""
    days: dict[str, set[date]] = defaultdict(set)
    navs: dict[str, dict[str, tuple[float, float]]] = defaultdict(dict)
    for file in root.rglob("*statement.xml"):
        doc = ET.parse(file).getroot()  # noqa: S314 - our own Flex pull
        ends = {(c.get("accountId"), c.get("toDate")): c.get("endingValue") for c in doc.iter("ChangeInNAV")}  # fmt: skip
        for c in doc.iter("ChangeInNAV"):
            navs[str(c.get("accountId"))][str(c.get("toDate"))] = (_n(c.get("startingValue")), _n(c.get("endingValue")))  # fmt: skip
        tied = 0
        for r in doc.iter("EquitySummaryByReportDateInBase"):
            account, day = str(r.get("accountId")), str(r.get("reportDate"))
            days[account].add(datetime.strptime(day, "%Y%m%d").date())
            if (end := ends.get((account, day))) is not None:
                tied += 1
                _need(abs(_n(r.get("total")) - _n(end)) <= 0.01, "NAV_DOES_NOT_TIE")
        if file == path:
            _need(tied > 0, "NAV_DOES_NOT_TIE")
        for s in doc.iter("FlexStatement"):
            stock = sum(
                _n(r.get("stock")) for r in s.iter("EquitySummaryByReportDateInBase")
            )
            held = sum(
                _n(p.get("positionValue")) * _n(p.get("fxRateToBase") or 1)
                for p in s.iter("OpenPosition")
                if p.get("levelOfDetail", "SUMMARY") == "SUMMARY"
            )
            _need(abs(held - stock) <= 0.05, "POSITION_MISSING")
    _need(bool(days), "NO_ROWS")
    for have in days.values():
        _trading_days(have)
    for by_day in navs.values():
        for a, b in zip(sorted(by_day), sorted(by_day)[1:], strict=False):
            if abs(by_day[a][1] - by_day[b][0]) > 0.01:
                # an account may move on a market holiday, which has no statement; on no other day
                first, last = (datetime.strptime(d, "%Y%m%d").date() for d in (a, b))
                between = (
                    first + timedelta(days=n) for n in range(1, (last - first).days)
                )
                _need(any(d.weekday() < 5 for d in between), "NAV_DOES_NOT_CHAIN")


def _matrixport(path: Path, root: Path, kind: str) -> None:
    rows = _rows(path)
    _need(bool(rows), "NO_ROWS")
    daily = _rows(path.with_name("daily_holdings.csv"))
    if (
        path.name == "nav_daily.csv"
    ):  # the provider itself skips days; daily_holdings says which
        _need(all(_n(r["nav"]) > 0 for r in rows), "NOT_A_NUMBER")
        nav = {r["day_timestamp_chicago"][:10]: _n(r["nav"]) for r in rows}
        for r in daily:
            if r["nav"]:
                day = r["chicago_date_at_utc_midnight"][:10]
                _need(abs(nav.get(day, 0.0) - _n(r["nav"])) <= 1e-9, "DAYS_MISSING")
        return
    if path.name == "daily_holdings.csv":
        _every_day([date.fromisoformat(r["utc_date"]) for r in daily])
        for r in daily:
            gap = _n(r["share"]) * _n(r["nav"]) - _n(r["native_value"])
            _need(abs(gap) <= 0.01, "VALUE_IS_NOT_SHARES_X_PRICE")
        return
    held = sum(_n(r["shares"]) for r in _rows(path.with_name("holdings.csv")))
    newest = max(r["utc_date"] for r in daily)
    day = sum(_n(r["share"]) for r in daily if r["utc_date"] == newest)
    _need(abs(held - day) <= 1e-6, "SHARES_DIFFER_FROM_TRADES")
    if path.name == "subscription_details.csv":
        net = sum(_n(r["subscription_share"]) - _n(r["redemption_share"]) for r in rows)
        _need(abs(net - held) <= 1e-6, "SHARES_DIFFER_FROM_TRADES")


def _quantbase(path: Path, root: Path, kind: str) -> None:
    rows = _rows(path)
    _need(bool(rows), "NO_ROWS")
    if path.name.endswith("_pricehistory.csv"):
        _every_day([datetime.strptime(r["time"], "%m/%d/%Y").date() for r in rows])
        for r in rows:
            if _n(r["cost_basis"]) and _n(r["value"]):
                gap = _n(r["value"]) / _n(r["cost_basis"]) - 1 - _n(r["profit_loss"])
                _need(abs(gap) <= 0.0002, "RETURN_IS_NOT_VALUE_OVER_COST")
    elif path.name.endswith("_rebalance_history.csv"):
        weight: Counter[str] = Counter()
        for r in rows:
            weight[r["date"]] += _n(r["proportion"])  # type: ignore[assignment]
        _need(all(abs(w - 1) <= 0.001 for w in weight.values()), "WEIGHTS_DO_NOT_SUM_TO_ONE")  # fmt: skip
        held = _rows(path.with_name("dashboard_Volatis_Strategy_holdings.csv"))
        last = {r["symbol"] for r in rows if r["date"] == max(weight)}
        now = {r["symbol"] for r in held if not r["symbol"].startswith("$")}
        _need(last == now, "HOLDINGS_DIFFER_FROM_LAST_REBALANCE")
    else:
        held = _rows(path.with_name("dashboard_Volatis_Strategy_holdings.csv"))
        if path.name != "account_activity.csv":
            for r in held:
                gap = _n(r["quantity"]) * _n(r["latest_price"]) - _n(r["value"])
                tol = 0.006 * (_n(r["quantity"]) + _n(r["latest_price"])) + 0.01
                _need(abs(gap) <= tol, "VALUE_IS_NOT_SHARES_X_PRICE")
            _need(abs(sum(_n(r["percentage"]) for r in held) - 100) <= 0.1, "WEIGHTS_DO_NOT_SUM_TO_ONE")  # fmt: skip
        orders: Counter[str] = Counter()
        for r in _rows(path.with_name("account_activity.csv")):
            if r["activity_type"] == "order" and r["filled_at"]:
                orders[r["symbol"]] += _n(r["quantity"])  # type: ignore[assignment]
        listed = {r["symbol"] for r in held}
        _need(
            all(abs(n) <= 0.01 for s, n in orders.items() if s not in listed), "SHARES_DIFFER_FROM_TRADES"
        )  # fmt: skip
        for r in held:
            if not r["symbol"].startswith("$"):
                _need(abs(orders[r["symbol"]] - _n(r["quantity"])) <= 0.01, "SHARES_DIFFER_FROM_TRADES")  # fmt: skip


def _turingtrader(path: Path, root: Path, kind: str) -> None:
    if path.suffix == ".zip":
        import portfolio_strategy_history as history

        ends = history.qsi_archive_week_ends(path)
        gaps = (b - a for a, b in zip(ends, ends[1:], strict=False))
        _need(
            all(g.days <= 8 for g in gaps), "WEEK_MISSING"
        )  # a holiday moves an end by a day
        return
    if kind == "returns":
        data = _json(path)["data"]
        days = [datetime.strptime(r[0], "%m/%d/%Y").date() for r in data]
        _need(len(set(days)) == len(days), "DUPLICATE_DAYS")
        _trading_days(days)
        _need(all(_n(r[1]) > 0 for r in data), "NOT_A_NUMBER")
        return
    rows = _json(path)[1:]
    _need(bool(rows), "NO_ROWS")
    if kind == "holdings":
        weights = [sum(0.0 if r[2] == "---" else _n(r[2]) for r in rows)]
    else:
        weights = [sum(_n(w) for w in re.findall(r"=(-?[\d.]+)%", r[1])) for r in rows]
    if kind == "holdings":  # cash is a fund, so the list is the whole portfolio
        _need(weights and 95 <= sum(weights) <= 105, "WEIGHTS_DO_NOT_SUM_TO_ONE")
    _need(max(weights) > 0 and all(0 <= w <= 125 for w in weights), "WEIGHTS_DO_NOT_SUM_TO_ONE")  # fmt: skip


def _yahoo(path: Path, root: Path, kind: str) -> None:
    doc = _json(path)
    bars: dict[str, list[str]] = defaultdict(list)
    for r in doc["rows"]:
        bars[r["Ticker"]].append(r["Date"])
        low, high, close = _n(r["Low"]), _n(r["High"]), _n(r["Close"])
        _need(0 < close and low * 0.9999 <= close <= high * 1.0001, "BAD_PRICE_BAR")
    _need(set(bars) == set(doc["tickers"]), "TICKER_MISSING")
    ends = set()
    for ticker, stamps in bars.items():
        _need(len(set(stamps)) == len(stamps), "DUPLICATE_DAYS")
        days = [date.fromisoformat(s[:10]) for s in stamps]
        _trading_days(days, foreign="." in ticker)
        ends.add(max(days))
    _need(len(ends) == 1, "TICKERS_END_ON_DIFFERENT_DAYS")
    if path.name == "yahoo-tt-daily-history.json":
        first = min(date.fromisoformat(s[:10]) for s in bars["SPY"])
        runs = root.parents[1] / "tt_qsi_series"
        files = list(runs.rglob("tt-*__holdings-history.json"))
        _need(bool(files), "CAPTURE_TURINGTRADER_FIRST")
        for file in files:
            for day, weights in _json(file)[1:]:
                if datetime.strptime(day.split()[0], "%m/%d/%Y").date() >= first:
                    held = {t.replace(".", "-") for t, w in re.findall(r"([\w.^-]+)=(-?[\d.]+)%", weights) if _n(w)}  # fmt: skip
                    _need(held <= set(bars), "TICKER_MISSING")


def _prices(path: Path, root: Path, kind: str) -> None:
    pulls = [sorted((r["symbol"], r["date"], r["close"]) for r in _rows(path.with_name(f"prices-{x}.csv"))) for x in "ab"]  # fmt: skip
    _need(pulls[0] == pulls[1], "TWO_PULLS_DIFFER")
    if path.suffix == ".json":
        bars = _json(path)["chart"]["result"][0]
        closes = Counter(f"{c:.4f}" for c in bars["indicators"]["quote"][0]["close"] if c is not None)  # fmt: skip
        _need(Counter(r[2] for r in pulls[0]) <= closes, "TWO_PULLS_DIFFER")
    symbols = {r[0] for r in pulls[0]}
    fx = symbols == {"EURUSD=X"}
    _need(symbols == ({"EURUSD=X"} if "eurusd" in str(root.parent.name) else {"TQQQ", "SHV"}), "TICKER_MISSING")  # fmt: skip
    for symbol in symbols:
        _trading_days((date.fromisoformat(d) for s, d, _c in pulls[0] if s == symbol), foreign=fx)  # fmt: skip


def _robuxio(path: Path, root: Path, kind: str) -> None:
    rows = _json(path)["performance"]["cumulative"]
    _every_day([date.fromisoformat(r["date"]) for r in rows])
    _need(all(_n(r["Robuxio High Vol"]) > -1 for r in rows), "NOT_A_NUMBER")


def _french(path: Path, root: Path, kind: str) -> None:
    daily = [s for s in _json(path)["sections"] if s["rows"] and len(str(s["rows"][0]["period"])) == 8]  # fmt: skip
    _need(bool(daily), "NO_ROWS")
    for section in daily:
        days = [datetime.strptime(str(r["period"]), "%Y%m%d").date() for r in section["rows"]]  # fmt: skip
        _need(len(set(days)) == len(days), "DUPLICATE_DAYS")
        _trading_days(days)
        for r in section["rows"][-250:]:  # -99.99 is the library's "missing"
            _need(all(v is not None and _n(v) > -99 for k, v in r.items() if k != "period"), "NOT_A_NUMBER")  # fmt: skip


def _audit(path: Path, root: Path, kind: str) -> None:
    _as_of, checks = adapters.model_vs_actual_audit(path.parent, name=path.name)
    _need(checks["reader_parses"]().ok, "READER_REFUSES")


def _grizzly(path: Path, root: Path, kind: str) -> None:
    from quant_engine.web_contracts import parse_trade_history_csv

    ends = set()
    for name in (
        "live",
        "blended",
    ):  # one model, two start dates: a cut file ends on an earlier trade
        files = sorted(path.parent.glob(f"*-{name}.body"))
        _need(bool(files), "SIBLING_FILE_MISSING")
        parse_trade_history_csv(files[-1].read_bytes())
        rows = files[-1].read_text(encoding="utf-8-sig").strip().splitlines()
        ends.add(tuple(rows[-1].split(",")[:3]))
    _need(len(ends) == 1, "FILES_END_ON_DIFFERENT_TRADES")


CHECKS: dict[str, Callable[[Path, Path, str], None]] = {
    "p123_model_live": _p123,
    "schwab_balances_nav": _schwab,
    "schwab_daily_cash": _schwab_cash,
    "john_hancock_nav": _john_hancock,
    "composer_balance": _composer,
    "ibkr_flex_history": _ibkr,
    "matrixport_margin": _matrixport,
    "vtma_volatis_robuxio_models": _quantbase,
    "tt_qsi_series": _turingtrader,
    "yahoo_market_data": _yahoo,
    "governed_price_tqqq_shv": _prices,
    "governed_price_eurusd": _prices,
    "robuxio_track_record": _robuxio,
    "french_factors": _french,
    "model_vs_actual_audit_input": _audit,
    "grizzlybulls_signals": _grizzly,
}


# a book that holds other books: the site exports no trades or positions for it
BOOK_OF_BOOKS = "strategy_1853549_"


def problem(source_id: str, item: cp.Item, path: Path, root: Path) -> str | None:
    """The stable code of what is wrong with ``path``, or None. ``root`` is the recorded run that holds it."""
    if (
        source_id == "p123_model_live"
        and (item.ends_on or path.name.startswith(BOOK_OF_BOOKS))
        and item.kind != "returns"
    ):  # nor for a stopped simulation: "no rows" and the starting cash, nothing else will do
        text = path.read_text(encoding="utf-8-sig").replace('"', "")
        empty = "no rows" if item.kind == "holdings" else "Date,Symbol,Type"
        whole = item.kind == "holdings" or ",CASH," in text
        return None if text.startswith(empty) and whole else "UNREADABLE"
    try:
        CHECKS[source_id](path, root, item.kind)
    except Bad as exc:
        return str(exc)
    except Exception:  # noqa: BLE001 - whatever a broken file raises, it is a refused file
        return "UNREADABLE"
    return None
