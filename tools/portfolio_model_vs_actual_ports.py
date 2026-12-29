"""Model-vs-actual port files for one cycle, from hash-pinnable inputs named on the command line.

The method is the data-bridge port method (sprint-data-bridge/d-ports: bridge.py, decomp.py, decomp_aif.py,
robx.py), with every path, date and account taken from the arguments or the ledger.  ``eu`` and ``aif`` write
one epoch of daily account-minus-model components; ``robuxio`` recomputes the owner window;
``volatis`` re-derives the fund window since its last audited close; ``qsi`` chains the new vendor weeks.  Each file is the
``--input`` of ``portfolio_model_vs_actual_spec.py``.
"""

from __future__ import annotations

import argparse
import bisect
import collections
import csv
import datetime as dt
import glob
import json
import math
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
import xml.etree.ElementTree as ET

from quant_engine.core import check_entry_interpreter

# strategy facts fixed by owner rulings, not by a cycle
ROBUXIO_START = "2025-12-06"
ROBUXIO_EVENT_DAYS = ("2026-02-24", "2026-02-25", "2026-02-26")
VOLATIS_FUND = "107"
VOLATIS_BASE = "2026-09-17"  # last day of the audited window
QSI_TICKERS = tuple(
    "BIL SQQQ TYD TMF DGP UTSL UGE CURE SPXL TQQQ FAS ERX TECL SOXL EFO".split()
)
QSI_SHARE_KINDS = (
    "Buy",
    "Sell",
    "Journaled Shares",
    "Reinvest Shares",
    "Stock Split",
    "Spin-off",
)
EU_PARTS = (
    "execution",
    "commissions",
    "withholding",
    "interest",
    "fees_other",
    "fx_cash",
)


class PortError(ValueError):
    """An input does not close to the requested window."""


def _rows(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def fx_table(patterns: Sequence[str]) -> dict[str, dict[str, float]]:
    """``{currency: {date: USD rate}}`` from the ConversionRate rows of the IBKR Flex XML files."""

    rates: dict[str, dict[str, float]] = collections.defaultdict(dict)
    files = [f for p in patterns for f in sorted(glob.glob(p, recursive=True))]
    if not files:
        raise PortError("no Flex XML file matches")
    for name in files:
        for _, el in ET.iterparse(name, events=("start",)):
            if el.tag == "ConversionRate" and el.get("toCurrency") == "USD":
                day = el.attrib["reportDate"]
                rates[el.attrib["fromCurrency"]][
                    f"{day[:4]}-{day[4:6]}-{day[6:8]}"
                ] = float(el.attrib["rate"])
    return dict(rates)


def rate(rates: Mapping[str, Mapping[str, float]], currency: str, day: str) -> float:
    if currency == "USD":
        return 1.0
    days = sorted(rates[currency])
    return rates[currency][days[bisect.bisect_right(days, day) - 1]]


def bridge(
    ledger: Mapping[str, Any],
    rates: Mapping[str, Mapping[str, float]],
    strategy_id: str,
) -> list[dict[str, Any]]:
    """The daily USD bridge of the strategy's one account: NAV change split into named parts."""

    accounts = {
        r["account_id"]
        for r in ledger["nav_observations"]
        if r.get("strategy_id") == strategy_id
    }
    if len(accounts) != 1:
        raise PortError(f"{strategy_id}: expected one account, got {sorted(accounts)}")
    account = accounts.pop()

    def fx(currency: str, day: str) -> float:
        return rate(rates, currency, day)

    securities = {s["security_id"]: s for s in ledger["securities"]}
    positions: dict[str, dict[str, tuple[float, float, str]]] = collections.defaultdict(
        dict
    )
    for r in ledger["positions"]:
        if r["account_id"] == account and r["asset_category"] == "STK":
            positions[r["as_of_date"]][r["security_id"]] = (
                float(r["quantity"]),
                float(r["mark_price"]),
                securities[r["security_id"]]["currency"],
            )
    cash: dict[str, dict[str, float]] = collections.defaultdict(dict)
    for r in ledger["financing_liability_observations"]:
        if (
            r["account_id"] == account
            and r["measurement_basis"] == "TRADE_DATE_CASH_BALANCE"
            and r.get("aggregation_level") != "BASE_SUMMARY"
        ):
            cash[r["as_of_date"]][r["amount"]["currency"]] = float(r["amount"]["value"])
    nav = {
        r["as_of_date"]: float(r["nav"]["value"])
        for r in ledger["nav_observations"]
        if r["account_id"] == account
        and r["nav"].get("value") is not None
        and r["as_of_date"] >= "2025-11-20"
    }
    flows: dict[str, float] = collections.defaultdict(float)
    for f in ledger["flows"]:
        if f["account_id"] == account and f["amount"].get("value") is not None:
            day = f["nav_recognition_date"]
            flows[day] += float(f["amount"]["value"]) * fx(f["amount"]["currency"], day)
    trades: dict[str, list[Mapping[str, Any]]] = collections.defaultdict(list)
    for t in ledger["transactions"]:
        if t["account_id"] == account:
            trades[t["event_date"]].append(t)
    days = sorted(nav)
    if not any(cash.get(d) for d in days):
        for d in days:
            held = sum(q * m * fx(c, d) for q, m, c in positions.get(d, {}).values())
            cash[d] = {"USD": nav[d] - held}
    rows = []
    for d0, d in zip(days, days[1:]):
        before, after = positions.get(d0, {}), positions.get(d, {})
        price = held_fx = slip = commissions = cash_fx = 0.0
        other: dict[str, float] = collections.defaultdict(float)
        for sid, (q0, m0, c) in before.items():
            if sid in after:
                m1 = after[sid][1]
            else:
                closes = [
                    float(t["close_price"])
                    for t in trades[d]
                    if t.get("security_id") == sid and t.get("close_price")
                ]
                m1 = closes[0] if closes else m0
            price += q0 * (m1 - m0) * fx(c, d0)
            held_fx += q0 * m1 * (fx(c, d) - fx(c, d0))
        for t in trades[d]:
            kind, amount = t["kind"], t.get("amount") or {}
            value = amount.get("value")
            if kind.startswith("TRADE"):
                fee = t.get("commission") or {}
                if fee.get("value") is not None:
                    commissions += float(fee["value"]) * fx(fee["currency"], d)
                if float(t.get("close_price") or 0) != 0:  # zero: an FX conversion
                    currency = securities[t["security_id"]]["currency"]
                    edge = float(t["close_price"]) - float(t["execution_price"])
                    slip += float(t["quantity"]) * edge * fx(currency, d)
            elif value is not None:
                other[kind.split(":")[1]] += float(value) * fx(amount["currency"], d)
        for c, balance in cash.get(d0, {}).items():
            cash_fx += balance * (fx(c, d) - fx(c, d0))

        def accrual(day: str, held: Mapping[str, tuple[float, float, str]]) -> float:
            return (
                nav[day]
                - sum(q * m * fx(c, day) for q, m, c in held.values())
                - sum(v * fx(c, day) for c, v in cash.get(day, {}).items())
            )

        rows.append(
            {
                "date": d,
                "prev": d0,
                "nav0": nav[d0],
                "gross0": sum(q * m * fx(c, d0) for q, m, c in before.values()),
                "price_local": price,
                "fx_holdings": held_fx,
                "fx_cash": cash_fx,
                "execution": slip,
                "commissions": commissions,
                "dividends": other["Dividends"] + other["Payment In Lieu Of Dividends"],
                "withholding": other["Withholding Tax"],
                "interest": other["Broker Interest Paid"]
                + other["Broker Interest Received"],
                "fees_other": other["Other Fees"],
                "accruals_other": accrual(d, after) - accrual(d0, before),
            }
        )
    return rows


def link(
    rows: Sequence[Mapping[str, Any]], parts: Sequence[str]
) -> tuple[float, float, dict[str, float]]:
    """Compound the daily returns; each part is weighted by the account wealth, the rest is ``linking``."""

    account = model = 1.0
    total = {k: 0.0 for k in parts}
    for row in rows:
        for k in parts:
            total[k] += account * row["parts"][k]
        account *= 1 + row["ra"]
        model *= 1 + row["m"]
    total["linking"] = (account - model) - sum(total.values())
    return account - 1, model - 1, total


def _strategy_returns(
    ledger: Mapping[str, Any], strategy_id: str
) -> dict[str, float]:
    return {
        r["date"]: float(r["return"])
        for r in ledger["strategy_returns"]
        if r["strategy_id"] == strategy_id
    }


def eu_model(path: Path, rates: Mapping[str, Mapping[str, float]]) -> Any:
    """The designer EUR curve and the EUR move of one day, as a function of (previous day, day)."""

    level, levels = 1.0, {}
    for row in sorted(_rows(path), key=lambda r: r["date"]):
        level *= 1 + float(row["return"])
        levels[row["date"]] = level

    def at(previous: str, day: str) -> tuple[float, float] | None:
        if previous not in levels or day not in levels:
            return None
        move = rate(rates, "EUR", day) / rate(rates, "EUR", previous) - 1
        return levels[day] / levels[previous] - 1, move

    return at


def book_model(path: Path) -> dict[str, float]:
    """Daily return of the P123 book performance export, net of cash added."""

    def number(row: Mapping[str, str], key: str) -> float:
        return float((row.get(key) or "0").replace(",", ""))

    table = _rows(path)
    return {
        b["Date"]: (number(b, "Total Equity") - number(b, "Cash Added"))
        / number(a, "Total Equity")
        - 1
        for a, b in zip(table, table[1:])
    }


def daily_gap(
    kind: str,
    rows: Sequence[Mapping[str, Any]],
    returns: Mapping[str, float],
    model: Any,
    start: str,
    end: str,
) -> list[dict[str, Any]]:
    out = []
    for x in rows:
        day = x["date"]
        if not start <= day <= end:
            continue
        found = model(x["prev"], day) if kind == "eu" else model.get(day)
        if day not in returns or found is None:
            raise PortError(f"{day}: no account return or no model return")
        nav0, gross = x["nav0"], x["gross0"]
        leverage = gross / nav0 - 1
        if kind == "eu":
            native, move = found
            m = (1 + native) * (1 + move) - 1
            held, held_fx = x["price_local"] / gross, x["fx_holdings"] / gross
            parts = {
                "holdings_vs_model_price": held - native,
                "holdings_vs_model_fx": held_fx - move,
                "model_cross_term": -native * move,
                "leverage_exposure": (held + held_fx) * leverage,
            }
            names: Sequence[str] = EU_PARTS
        else:
            m = found
            held = x["price_local"] / gross if gross else 0.0
            parts = {
                "holdings_vs_model": held - m,
                "leverage_exposure": held * leverage,
            }
            names = EU_PARTS[:-1]
        parts.update({k: x[k] / nav0 for k in names})
        parts["dividends_account_vs_model"] = x["dividends"] / nav0
        parts["accruals_other"] = x["accruals_other"] / nav0
        gap = returns[day] - m
        parts["unreconciled"] = gap - sum(parts.values())
        out.append({"date": day, "ra": returns[day], "m": m, "parts": parts})
    if not out or out[-1]["date"] != end:
        raise PortError(f"the inputs do not reach {end}")
    return out


def epoch(kind: str, gaps: Sequence[Mapping[str, Any]], start: str) -> dict[str, Any]:
    account, model, total = link(gaps, list(gaps[0]["parts"]))
    return {
        "start": start,
        "end": gaps[-1]["date"],
        "days": len(gaps),
        "account_pct": account * 100,
        "model_usd_pct" if kind == "eu" else "model_book_pct": model * 100,
        "gap_pp": (account - model) * 100,
        "components": [
            {"component": k, "pp": v * 100, "tag": "D"} for k, v in total.items()
        ],
    }


def robuxio(
    nav_csv: Path,
    reference_csv: Path,
    ledger: Mapping[str, Any],
    end: str,
    account_id: str,
    usd_in: float,
) -> dict[str, Any]:
    """Log waterfall of the vendor reference, the Matrixport product NAV and the ledger account NAV."""

    nav = {
        r["day_timestamp_utc"][:10]: (float(r["nav"]), float(r["before_fee_nav"]))
        for r in _rows(nav_csv)
    }
    level, reference = 1.0, {}
    for row in sorted(_rows(reference_csv), key=lambda r: r["date"]):
        level *= 1 + float(row["return"])
        reference[row["date"]] = level
    account = {
        r["as_of_date"]: float(r["nav"]["value"])
        for r in ledger["nav_observations"]
        if r["account_id"] == account_id and r["nav"].get("value")
    }

    def shift(day: str, days: int) -> str:
        return (dt.date.fromisoformat(day) + dt.timedelta(days=days)).isoformat()

    start = ROBUXIO_START
    try:
        g0, g1 = reference[shift(start, -1)], reference[shift(end, -1)]
        gross = math.log(g1 / g0)
        before_fee = math.log(nav[end][1] / nav[start][1])
        net = math.log(nav[end][0] / nav[start][0])
        event = sum(
            math.log(nav[shift(e, 1)][1] / nav[e][1])
            - math.log(reference[e] / reference[shift(e, -1)])
            for e in ROBUXIO_EVENT_DAYS
        )
        first, last = account[start], account[end]
    except KeyError as exc:
        raise PortError(f"an input has no value for {exc}") from exc
    return {
        "window": [start, end],
        "days": len([d for d in account if start <= d <= end]),
        "gross_ln": gross,
        "bf_ln": before_fee,
        "nav_ln": net,
        "fees": net - before_fee,
        "event": event,
        "track_ex": before_fee - gross - event,
        "conv": math.log(first / usd_in),
        "basis": math.log(last / first) - net,
        "gross_simple": g1 / g0 - 1,
        "acct_simple": last / usd_in - 1,
    }


def yahoo(patterns: Sequence[str]) -> dict[str, dict[str, dict[str, Any]]]:
    """``{ticker: {date: row}}`` from captured Yahoo history artifacts (unadjusted files with Adj Close)."""

    out: dict[str, dict[str, dict[str, Any]]] = collections.defaultdict(dict)
    files = [
        f
        for p in patterns
        for f in sorted(glob.glob(p, recursive=True))
        if not f.endswith("manifest.json")
    ]
    if not files:
        raise PortError("no Yahoo artifact matches")
    for name in files:
        for row in json.loads(Path(name).read_bytes())["rows"]:
            if row.get("Close") and row.get("Adj Close"):
                out[row["Ticker"]][row["Date"][:10]] = row
    return dict(out)


def _day(day: str, days: int) -> str:
    return (dt.date.fromisoformat(day) + dt.timedelta(days=days)).isoformat()


def _last(table: Mapping[str, Any], day: str) -> str:
    days = sorted(table)
    return days[bisect.bisect_right(days, day) - 1]


def _no_split(prices: Mapping[str, Any], ticker: str, after: str, end: str) -> None:
    for day, row in prices[ticker].items():
        if after < day <= end and row.get("Stock Splits"):
            raise PortError(f"{ticker} split on {day}: the method does not cover it")


def volatis(
    ledger: Mapping[str, Any],
    activity: Sequence[Mapping[str, str]],
    prices: Mapping[str, Mapping[str, Mapping[str, Any]]],
    end: str,
) -> dict[str, Any]:
    """Ordered waterfall from the signal-close model to the fund NAV chain, ``VOLATIS_BASE`` to ``end``."""

    base_day, sid = VOLATIS_BASE, "volatis-strategy"
    nav = {
        r["as_of_date"]: float(r["nav"]["value"])
        for r in ledger["nav_observations"]
        if r.get("strategy_id") == sid and r["nav"].get("value") is not None
    }
    if end not in nav or base_day not in nav:
        raise PortError(f"the ledger NAV does not cover {base_day}..{end}")
    flows: dict[str, float] = collections.defaultdict(float)
    for r in ledger["capital_anchors"]:
        if r.get("strategy_id") == sid:
            flows[r["economic_fill_timestamp"][:10]] += float(r["amount"]["value"])
    orders: dict[str, list[Mapping[str, str]]] = collections.defaultdict(list)
    for r in activity:
        if r["activity_type"] == "order" and r["fund"] == VOLATIS_FUND:
            orders[r["transaction"]].append(r)
    fee_sells: dict[str, float] = collections.defaultdict(float)
    for r in ledger["transactions"]:
        if r.get("strategy_id") == sid and r["kind"] == "FEE_FUNDING_SELL":
            filled = [
                o["filled_at"] for o in orders[r["source_record_id"]] if o["filled_at"]
            ]
            fee_sells[min(filled)[:10]] -= float(r["amount"]["value"])

    booked = []
    for r in activity:
        if r["activity_type"] == "dividend":
            m = re.search(
                r"Cash DIV @ ([0-9.]+), Pos QTY: [0-9.]+, Rec Date: (\d{4}-\d\d-\d\d)",
                r["description"],
            )
            if m:
                booked.append((r["symbol"], m.group(2), float(m.group(1))))

    flips, events = [], []
    for r in activity:
        if r["activity_type"] != "filled_txn" or r["fund"] != VOLATIS_FUND:
            continue
        legs = [o for o in orders[r["id"]] if o["symbol"] != "$USD"]
        if r["type"] == "RBLNC" and legs:
            flips.append(
                {
                    "at": max(o["filled_at"] for o in legs),
                    "txn": r["id"],
                    "legs": [
                        (
                            o["symbol"],
                            float(o["quantity"]),
                            abs(float(o["cost_basis"]) / float(o["quantity"])),
                        )
                        for o in legs
                    ],
                }
            )
        elif r["type"] in ("BUY", "SELL"):
            events += [
                (o["filled_at"], None, o["symbol"], float(o["quantity"]))
                for o in legs
                if o["filled_at"]
            ]
    events += [(f["at"], f, "", 0.0) for f in flips]
    held: dict[str, float] = collections.defaultdict(float)
    last_px: dict[str, float] = {}
    for _, flip, symbol, quantity in sorted(events, key=lambda e: e[0]):
        if flip is None:
            held[symbol] += quantity
            continue
        for sym, q, px in flip["legs"]:
            held[sym] += q
            last_px[sym] = px
        flip["day"] = flip["at"][:10]
        # a fill before 16:00 UTC executes the previous weekday's signal
        signal = flip["day"]
        if int(flip["at"][11:13]) < 16:
            signal = _day(signal, -1)
            while dt.date.fromisoformat(signal).weekday() >= 5:
                signal = _day(signal, -1)
        flip["signal"] = signal
        flip["state"] = {k: v for k, v in held.items() if abs(v) > 1e-3}
        flip["pin"] = dict(last_px)
    flips.sort(key=lambda f: f["at"])
    window = [f for f in flips if base_day <= f["day"] < end]
    if not window or window[0]["day"] != base_day:
        raise PortError(f"no fund rebalance on the base day {base_day}")

    def px(sym: str, day: str, key: str) -> float:
        if day not in prices.get(sym, {}):
            raise PortError(f"no Yahoo bar for {sym} on {day}")
        return float(prices[sym][day][key])

    model = fill_total = fill_price = 0.0
    marks = []  # (flip day, stop, weights, pins, ln levels at stop) for the dollar chains
    for n, flip in enumerate(window):
        nxt = window[n + 1] if n + 1 < len(window) else None
        stop = nxt["day"] if nxt else end
        symbols = sorted(flip["state"])
        value = {s: flip["state"][s] * flip["pin"][s] for s in symbols}
        total = price_only = signal = 0.0
        for s in symbols:
            _no_split(prices, s, base_day, end)
            weight, pin = value[s] / sum(value.values()), flip["pin"][s]
            out = nxt["pin"].get(s, pin) if nxt else px(s, end, "Close")
            own = {
                rd: v for sym, rd, v in booked if sym == s and flip["day"] < rd <= stop
            }
            paid = sum(v for sym, rd, v in booked if sym == s and rd in own)
            if not nxt:  # ex-date inside the open window, not booked yet
                paid += sum(
                    float(row["Dividends"])
                    for d, row in prices[s].items()
                    if flip["day"] < d <= stop and row.get("Dividends") and d not in own
                )
            total += weight * (out + paid) / pin
            price_only += weight * out / pin
            signal += (
                weight * px(s, stop, "Adj Close") / px(s, flip["signal"], "Adj Close")
            )
        model += math.log(signal)
        fill_total += math.log(total)
        fill_price += math.log(price_only)
        weights = {s: value[s] / sum(value.values()) for s in symbols}
        marks.append(
            (flip["day"], stop, weights, flip["pin"], (model, fill_total, fill_price))
        )

    # replay: start-of-day holdings at the Yahoo close, on the same bases as the NAV chain
    first = window[0]
    done = max(o["filled_at"] for o in orders[first["txn"]])
    cash = [
        float(o["quantity"])
        for o in orders[first["txn"]]
        if o["symbol"] == "$USD" and float(o["quantity"]) > 0
    ][-1]
    holdings = collections.defaultdict(float, first["state"])
    holdings["$USD"] = cash
    later: dict[str, list[tuple[str, float]]] = collections.defaultdict(list)
    for r in activity:
        if r["activity_type"] == "order" and r["fund"] == VOLATIS_FUND:
            if r["filled_at"] > done:
                later[r["filled_at"][:10]].append((r["symbol"], float(r["quantity"])))
    net = gross = replay = 0.0
    chained = {base_day: (0.0, 0.0)}  # day -> (gross, net) ln level of the NAV chain
    previous, day = nav[base_day], base_day
    for symbol, quantity in later.pop(day, []):
        holdings[symbol] += quantity
    while day < end:
        day = _day(day, 1)
        value = holdings["$USD"] + sum(
            q * float(prices[s][_last(prices[s], day)]["Close"])
            for s, q in holdings.items()
            if s != "$USD" and abs(q) > 1e-9
        )
        flow = flows.get(_day(day, -1), 0.0)
        with_fees = previous + flow
        before_fees = with_fees - fee_sells.get(_day(day, -1), 0.0)
        if day not in nav or nav[day] <= 0 or before_fees <= 0:
            raise PortError(f"the ledger NAV chain breaks on {day}")
        net += math.log(nav[day] / with_fees)
        gross += math.log(nav[day] / before_fees)
        replay += math.log(value / before_fees)
        chained[day] = (gross, net)
        previous = nav[day]
        for symbol, quantity in later.pop(day, []):
            holdings[symbol] += quantity

    marking = gross - replay
    steps = (
        ("exec_signal_to_fill", fill_total - model),
        ("dividends_not_in_NAV", fill_price - fill_total),
        ("cash_buffer_sizing", gross - fill_price - marking),
        ("nav_marking_timing_vs_yahoo_close", marking),
        ("infund_fee_sells", net - gross),
    )
    level, rows = model, []
    for name, ln in steps:
        rows.append(
            (name, 100 * (math.exp(level + ln) - math.exp(level)))
        )
        level += ln
    account_pct, model_pct = 100 * math.expm1(net), 100 * math.expm1(model)
    rows.append(
        ("residual_unexplained", account_pct - model_pct - sum(v for _, v in rows))
    )
    def level_at(kind: int, day: str) -> float:
        out = 0.0
        for start, stop, weights, pins, levels in marks:
            if day <= start:
                break
            if day >= stop:
                out = levels[kind]
                continue
            key = "Close" if kind else "Adj Close"
            out += math.log(
                sum(
                    w * px(s, day, key) / (pins[s] if kind else px(s, start, key))
                    for s, w in weights.items()
                )
            )
            break
        return out

    # flow-weighted terminal values of the counterfactual chains, the audit's dollar convention
    money = [(base_day, nav[base_day])] + sorted(
        (d, v) for d, v in flows.items() if base_day < d <= end
    )
    chains = [
        sum(v * math.exp(level_at(kind, end) - level_at(kind, d)) for d, v in money)
        for kind in range(3)
    ] + [
        sum(v * math.exp(chained[end][k] - chained[d][k]) for d, v in money)
        for k in range(2)
    ]
    ln_keys = (
        "exec_ln_pp",
        "dividends_not_in_NAV_ln_pp",
        "cash_buffer_sizing_marking_ln_pp",
        "infund_fee_sells_ln_pp",
    )
    exe = dict(
        zip(
            ln_keys,
            (
                100 * (fill_total - model),
                100 * (fill_price - fill_total),
                100 * (gross - fill_price),
                100 * (net - gross),
            ),
        ),
        model_signal_ln_pp=100 * model,
        R1_cash_buffer_sizing_ln_pp=100 * (gross - fill_price - marking),
        R2_nav_marking_vs_yahoo_close_ln_pp=100 * marking,
    )
    return {
        "dollar_chains": {
            "cutoff_exe": exe,
            "nav_start": nav[base_day],
            "nav_end": nav[end],
            "Vd": dict(enumerate(chains)),
        },
        "window": [_day(base_day, 1), end],
        "account_pct": account_pct,
        "model_pct": model_pct,
        "gap_pp": account_pct - model_pct,
        "ordered_waterfall_simple_pp": [
            {"component": k, "ordered_simple_pp": v, "tag": "D"} for k, v in rows
        ],
    }


def vendor_weeks(path: Path) -> dict[str, dict[str, Any]]:
    """The vendor weekly file: 3x gross, net and the target weights of each week."""

    import openpyxl

    sheet = openpyxl.load_workbook(path, data_only=True, read_only=True).active
    sheet.reset_dimensions()  # the vendor file declares a stale used range
    out = {}
    for r in list(sheet.iter_rows(values_only=True))[1:]:
        if not r[0]:
            continue
        weights: dict[str, float] = collections.defaultdict(float)
        for token, w in zip(r[4].replace(" / ", " ").split(), r[8].split(" / ")):
            weights["UTSL" if token == "UPW" else token] += float(w)
        out[r[0].date().isoformat()] = {
            "gross": r[2],
            "net": r[3],
            "weights": dict(weights),
        }
    return out


def qsi_week(
    ledger: Mapping[str, Any],
    vendor: Mapping[str, Mapping[str, Any]],
    prices: Mapping[str, Mapping[str, Mapping[str, Any]]],
    previous: str,
    week: str,
) -> dict[str, float]:
    """One week's account-minus-vendor split, accounts combined by their opening NAV."""

    navs = {
        (r["account_id"], r["as_of_date"]): (
            float(r["nav"]["value"]),
            r.get("strategy_id"),
        )
        for r in ledger["nav_observations"]
        if r["nav"].get("value") is not None
    }
    accounts = sorted(a for (a, d), v in navs.items() if d == week and v[1] == "qsi")
    if not accounts or week not in vendor or previous not in vendor:
        raise PortError(f"no QSI account NAV or vendor row for {previous}..{week}")
    trades = [
        t
        for t in ledger["transactions"]
        if t["account_id"] in accounts and t.get("symbol") in (*QSI_TICKERS, "UPW")
    ]

    def price(t: str, day: str, key: str) -> float:
        if t not in prices or day not in prices[t]:
            raise PortError(f"no Yahoo bar for {t} on {day}")
        row = prices[t][day]
        if key == "raw_open":
            return float(row["Open"])
        if key == "raw_close":
            return float(row["Close"])
        adjust = 1.0 if key == "close" else float(row["Adj Close"]) / float(row["Close"])
        return float(row["Adj Close"] if key == "close" else row["Open"] * adjust)

    before = _last(prices["BIL"], previous)
    last = _last(prices["BIL"], week)
    if last != week:
        raise PortError(f"the Yahoo prices do not reach {week}")
    target = {s: vendor[week]["weights"].get(s, 0.0) for s in QSI_TICKERS}
    prior = {s: vendor[previous]["weights"].get(s, 0.0) for s in QSI_TICKERS}

    def friday(day: str) -> bool:
        return dt.date.fromisoformat(day).weekday() == 4

    def quantities(account: str, day: str) -> dict[str, float]:
        q = dict.fromkeys(QSI_TICKERS, 0.0)
        for t in trades:
            # Friday fills are after the close: they are not in that close's holdings
            if t["account_id"] != account or t["kind"] not in QSI_SHARE_KINDS:
                continue
            if t["event_date"] < day or (t["event_date"] == day and not friday(day)):
                sym = "UTSL" if t["symbol"] == "UPW" else t["symbol"]
                size = abs(float(t.get("quantity") or 0))
                q[sym] += -size if t["kind"] == "Sell" else size
        return q

    def deviation(held: Any, weight: Any, ret: Any) -> tuple[float, float, float]:
        size, wanted = sum(held.values()), sum(weight.values())
        if size <= 0:
            return 0.0, 0.0, 0.0
        scaled = {s: held[s] * wanted / size for s in held}
        missed = [s for s in QSI_TICKERS if (weight[s] > 0) != (held[s] > 0)]
        skipped = sum((scaled[s] - weight[s]) * ret[s] for s in missed)
        rounding = sum(
            (scaled[s] - weight[s]) * ret[s] for s in QSI_TICKERS if s not in missed
        )
        cash = (size / wanted - 1) * sum(scaled[s] * ret[s] for s in QSI_TICKERS)
        return skipped, rounding, cash

    total: dict[str, float] = collections.defaultdict(float)
    opening = 0.0
    for a in accounts:
        if (a, previous) not in navs:
            raise PortError(f"{a}: no NAV on {previous}")
        nav0, nav1 = navs[a, previous][0], navs[a, week][0]
        for sym, row_q in quantities(a, _day(week, 1)).items():
            seen = {
                p["as_of_date"]: float(p["quantity"])
                for p in ledger["positions"]
                if p["account_id"] == a
                and p.get("symbol") == sym
                and p.get("as_of_date") == week
            }
            if seen and abs(seen[week] - row_q) > 1e-6:
                raise PortError(f"{a} {sym}: fills do not give the held quantity")
        fills = [
            t
            for t in trades
            if t["account_id"] == a
            and t["kind"] in ("Buy", "Sell")
            and previous <= t["event_date"] <= week
            and (t["event_date"] > previous or friday(previous))
        ]
        entry = min((t["event_date"] for t in fills), default="")
        if not entry:
            entry = min(d for d in prices["BIL"] if d > before)
        at_close = entry <= before

        def enter(s: str, raw: bool = False) -> float:
            if at_close:
                return price(s, before, "raw_close" if raw else "close")
            return price(s, entry, "raw_open" if raw else "open")

        old = {s: enter(s) / price(s, before, "close") - 1 for s in QSI_TICKERS}
        new = {s: price(s, week, "close") / enter(s) - 1 for s in QSI_TICKERS}
        hold = {
            s: price(s, week, "close") / price(s, before, "close") - 1
            for s in QSI_TICKERS
        }
        label = {s: "UPW" if s == "UTSL" else s for s in QSI_TICKERS}
        independent = sum(
            target[s]
            * (price(label[s], week, "close") / price(label[s], before, "close") - 1)
            for s in QSI_TICKERS
        )
        same_weights = sum(target[s] * hold[s] for s in QSI_TICKERS)
        ideal = (1 + sum(prior[s] * old[s] for s in QSI_TICKERS)) * (
            1 + sum(target[s] * new[s] for s in QSI_TICKERS)
        ) - 1
        q_old, q_new = quantities(a, previous), quantities(a, week)
        held = {
            s: q_old[s] * price(s, before, "raw_close") / nav0 for s in QSI_TICKERS
        }
        pre = deviation(held, prior, old)
        moved = sum(held[s] * old[s] for s in QSI_TICKERS)
        value = {
            s: q_new[s] * enter(s, True) / (nav0 * (1 + moved)) for s in QSI_TICKERS
        }
        post = [v * (1 + moved) for v in deviation(value, target, new)]
        slippage = fees = 0.0
        for t in fills:
            day = t["event_date"]
            if day <= previous:
                continue
            ref = price(
                t["symbol"], day, "raw_close" if friday(day) else "raw_open"
            )
            sign = 1 if t["kind"] == "Buy" else -1
            slippage -= (
                sign
                * abs(float(t["quantity"]))
                * (float(t["execution_price"]) - ref)
                / nav0
            )
            fees -= float(t.get("fees_and_commission") or 0) / nav0
        gross = vendor[week]["gross"]
        parts = {
            "actual": nav1 / nav0 - 1,
            "model_reference": independent - gross,
            "composition": same_weights - independent + pre[1] + post[1],
            "timing": ideal - same_weights + pre[0] + post[0],
            "execution": slippage,
            "commissions": fees,
            "leverage": pre[2] + post[2],
        }
        for k, v in parts.items():
            total[k] += nav0 * v
        total["independent"] += nav0 * independent
        opening += nav0
    out = {k: v / opening for k, v in total.items()}
    out["model"] = float(vendor[week]["gross"])
    out["net"] = float(vendor[week]["net"])
    return out


def qsi(
    ledger: Mapping[str, Any],
    vendor: Mapping[str, Mapping[str, Any]],
    prices: Mapping[str, Mapping[str, Mapping[str, Any]]],
    previous: str,
    end: str,
) -> dict[str, Any]:
    """One epoch: the vendor weeks after ``previous`` through ``end``, chained."""

    weeks = sorted(d for d in vendor if previous < d <= end)
    if not weeks or weeks[-1] != end:
        raise PortError(f"the vendor file does not reach {end}")
    rows = [
        qsi_week(ledger, vendor, prices, a, b)
        for a, b in zip([previous, *weeks], weeks)
    ]
    account = model = net = own = 1.0
    for r in rows:
        account *= 1 + r["actual"]
        model *= 1 + r["model"]
        net *= 1 + r["net"]
        own *= 1 + r["independent"]
    names = (
        "model_reference",
        "composition",
        "timing",
        "execution",
        "commissions",
        "leverage",
    )
    comps = {k: 100 * sum(r[k] for r in rows) for k in names}
    weekly = sum(r["actual"] - r["model"] for r in rows)
    comps["linking"] = 100 * ((account - model) - weekly)
    comps["other"] = 100 * weekly - sum(comps[k] for k in names)
    return {
        "window": f"{_day(previous, 1)}..{end}",
        "status": "COMPLETE",
        "account_pct": 100 * (account - 1),
        "model_pct_vendor_gross": 100 * (model - 1),
        "gap_pp": 100 * (account - model),
        "memo_vendor_net": {"model_pct": 100 * (net - 1)},
        "independent_recompute_pct": 100 * (own - 1),
        "components": [
            {"component_id": k, "pp": v, "origin_tag": "I" if k == "other" else "D"}
            for k, v in comps.items()
        ],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", choices=("eu", "aif", "robuxio", "volatis", "qsi"))
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--model", type=Path, help="model series CSV or vendor xlsx")
    parser.add_argument("--activity", type=Path, help="Quantbase account_activity.csv")
    parser.add_argument("--yahoo", action="append", default=[], help="glob")
    parser.add_argument("--previous", help="end of the previous qsi epoch")
    parser.add_argument("--flex-xml", action="append", default=[], help="glob")
    parser.add_argument("--matrixport-nav", type=Path)
    parser.add_argument("--account", help="robuxio ledger account id")
    parser.add_argument("--usd-in", type=float, help="robuxio USD funded, net of costs")
    parser.add_argument("--start", help="first day of the new epoch (eu, aif)")
    parser.add_argument("--end", required=True, help="the cutoff")
    parser.add_argument("--epoch", help="the epoch key the derive recipe reads")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    refused = check_entry_interpreter(
        "the model-vs-actual ports", "model-vs-actual-ports"
    )
    if refused is not None:
        return refused
    ledger = json.loads(args.ledger.read_bytes())
    try:
        if args.port == "volatis":
            if not (args.activity and args.yahoo):
                parser.error("volatis needs --activity and --yahoo")
            result = {
                "cutoff": volatis(
                    ledger, _rows(args.activity), yahoo(args.yahoo), args.end
                )
            }
        elif not args.model:
            parser.error(f"{args.port} needs --model")
        elif args.port == "qsi":
            if not (args.previous and args.epoch and args.yahoo):
                parser.error("qsi needs --previous, --epoch and --yahoo")
            result = {
                args.epoch: qsi(
                    ledger,
                    vendor_weeks(args.model),
                    yahoo(args.yahoo),
                    args.previous,
                    args.end,
                )
            }
        elif args.port == "robuxio":
            if not (args.matrixport_nav and args.account and args.usd_in):
                parser.error("robuxio needs --matrixport-nav, --account and --usd-in")
            result = robuxio(
                args.matrixport_nav,
                args.model,
                ledger,
                args.end,
                args.account,
                args.usd_in,
            )
        else:
            if not (args.start and args.epoch and args.flex_xml):
                parser.error("eu and aif need --start, --epoch and --flex-xml")
            strategy = "p123-eu" if args.port == "eu" else "p123-ai-factor"
            rates = fx_table(args.flex_xml)
            model = (
                eu_model(args.model, rates)
                if args.port == "eu"
                else book_model(args.model)
            )
            gaps = daily_gap(
                args.port,
                bridge(ledger, rates, strategy),
                _strategy_returns(ledger, strategy),
                model,
                args.start,
                args.end,
            )
            result = {args.epoch: epoch(args.port, gaps, args.start)}
    except PortError as exc:
        raise SystemExit(f"model-vs-actual-ports: FAIL: {exc}") from exc
    with args.out.open("x", encoding="utf-8", newline="\n") as handle:
        json.dump(result, handle, indent=1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
