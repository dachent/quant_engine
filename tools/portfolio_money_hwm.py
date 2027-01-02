"""The portfolio high-water mark in money, from the epochs' own NAV and flow records.

Cumulative net gain is NAV minus net contributions, summed over every funded epoch,
closed ones included.  Daily amounts come from each epoch's observation trace (NAV and
flows as valued), never from a return times capital; a day a member is not valued
carries no amount and its result lands on the next valuation.

The check is a second route to every epoch's gain: the trace (valuation records) against
the epoch row (ledger capital: current value less opening capital and net flows).  They
are tied to the cent; a difference warns and is shown, and no value is adjusted.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Any, Final

BASIS: Final = "CUMULATIVE_NET_GAIN_USD_NAV_LESS_NET_CONTRIBUTIONS"
TIE_TOLERANCE_USD: Final = Decimal("0.005")


def _d(value: object) -> Decimal:
    return Decimal(str(value))


def ledger_gain(row: Mapping[str, Any]) -> Decimal:
    """The epoch's gain from its capital columns alone (no valuation trace)."""

    return (
        _d(row["current_value"])
        - _d(row["opening_capital"])
        - _d(row["deposits"])
        - _d(row["internal_in"])
        + _d(row["external_withdrawals"])
        + _d(row["internal_out"])
    )


def _epoch_path(
    row: Mapping[str, Any],
) -> tuple[dict[str, Decimal], dict[str, Decimal]] | None:
    """(gain by date, NAV by date) for one epoch, or None without a trace."""

    trace = row.get("observation_trace")
    links = trace.get("links") if isinstance(trace, Mapping) else None
    if not links:
        return None
    start, end = str(row["effective_start"]), str(row["end"])
    opening = _d(row["opening_capital"])
    gains: dict[str, Decimal] = defaultdict(Decimal)
    navs: dict[str, Decimal] = {start: opening}
    for link in links:
        if str(link["start_date"]) == start:
            # the first day's cost against the money put in (fees, first fills)
            gains[start] += _d(link["base_nav"]) - opening
            navs[start] = _d(link["base_nav"])
        if str(link["end_date"]) <= start:
            continue
        gains[str(link["end_date"])] += (
            _d(link["ending_nav"]) - _d(link["base_nav"]) - _d(link["net_flow"])
        )
        navs[str(link["end_date"])] = _d(link["ending_nav"])
    if row.get("post_liquidation_income") is not None:
        gains[end] += _d(row["post_liquidation_income"])
    return gains, navs


def build_money_hwm(rows: Sequence[Mapping[str, Any]], cutoff: str) -> dict[str, Any]:
    """The running peak of cumulative net gain, the shortfall and the worst drawdown."""

    warnings: list[str] = []
    gains: dict[str, Decimal] = defaultdict(Decimal)
    epochs: list[tuple[str, str, dict[str, Decimal]]] = []
    lines: list[dict[str, Any]] = []
    with localcontext() as context:
        context.prec = 50
        for row in rows:
            if row.get("status") != "OK" or row.get("gain") is None:
                warnings.append(
                    f"{row.get('strategy_id')} from {row.get('effective_start')}: "
                    f"no valued gain ({row.get('status')}); not in the high-water mark"
                )
                continue
            name = f"{row.get('strategy_id')} from {row.get('effective_start')}"
            path = _epoch_path(row)
            stated = _d(row["gain"])
            if path is None:
                warnings.append(f"{name}: no daily NAV records; not in the daily path")
                traced = None
            else:
                traced = sum(path[0].values(), Decimal(0))
                for day, amount in path[0].items():
                    gains[day] += amount
                epochs.append((str(row["effective_start"]), str(row["end"]), path[1]))
                for label, other in (
                    ("NAV records", traced),
                    ("ledger capital", ledger_gain(row)),
                ):
                    if abs(other - stated) > TIE_TOLERANCE_USD:
                        warnings.append(
                            f"{name}: gain {stated:.2f} USD but {label} give "
                            f"{other:.2f} (difference {other - stated:.2f})"
                        )
            lines.append(
                {
                    "account_id": row.get("account_id"),
                    "strategy_id": row.get("strategy_id"),
                    "effective_start": row.get("effective_start"),
                    "end": row.get("end"),
                    "gain_usd": str(stated),
                    "nav_records_gain_usd": None if traced is None else str(traced),
                }
            )
        if not gains:
            return {
                "schema_version": 1,
                "status": "UNAVAILABLE",
                "basis": BASIS,
                "warnings": warnings,
            }
        stated_total = sum((_d(line["gain_usd"]) for line in lines), Decimal(0))

        current, last = date.fromisoformat(min(gains)), date.fromisoformat(cutoff)
        total = Decimal(0)
        latest: dict[int, Decimal] = {}
        peak: tuple[Decimal, str, Decimal] | None = None
        worst: tuple[Decimal, str, Decimal, str, Decimal] | None = None
        path_rows: list[dict[str, str]] = []
        while current <= last:
            key = current.isoformat()
            total += gains.get(key, Decimal(0))
            capital = Decimal(0)
            for index, (start, end, navs) in enumerate(epochs):
                if key in navs:
                    latest[index] = navs[key]
                if start <= key <= end:
                    capital += latest.get(index, Decimal(0))
            if peak is None or total > peak[0]:
                peak = (total, key, capital)
            shortfall = peak[0] - total
            if worst is None or shortfall > worst[0]:
                worst = (shortfall, key, total, peak[1], peak[2])
            path_rows.append(
                {"as_of": key, "gain_usd": f"{total:.2f}", "hwm_usd": f"{peak[0]:.2f}"}
            )
            current += timedelta(days=1)
        assert peak is not None and worst is not None
        difference = total - stated_total
        if abs(difference) > TIE_TOLERANCE_USD:
            warnings.append(
                f"daily path ends at {total:.2f} USD but the epoch gains sum to "
                f"{stated_total:.2f} (difference {difference:.2f})"
            )
        shortfall = peak[0] - total

        def share(amount: Decimal, capital: Decimal) -> str | None:
            return (
                str((amount / capital).quantize(Decimal("0.000001")))
                if capital > 0
                else None
            )

        return {
            "schema_version": 1,
            "status": "AVAILABLE",
            "basis": BASIS,
            "check_status": "WARN" if warnings else "TIED_TO_EPOCH_GAINS",
            "warnings": warnings,
            "complete_through": cutoff,
            "window_start": path_rows[0]["as_of"],
            "epoch_count": len(lines),
            "current_gain_usd": f"{total:.2f}",
            "epoch_gain_sum_usd": f"{stated_total:.2f}",
            "difference_usd": f"{difference:.2f}",
            "hwm_usd": f"{peak[0]:.2f}",
            "hwm_date": peak[1],
            "capital_at_hwm_usd": f"{peak[2]:.2f}",
            "shortfall_usd": f"{shortfall:.2f}",
            "shortfall_of_capital_at_hwm": share(shortfall, peak[2]),
            "maximum_drawdown_usd": f"{worst[0]:.2f}",
            "maximum_drawdown_date": worst[1],
            "maximum_drawdown_peak_date": worst[3],
            "maximum_drawdown_of_capital_at_peak": share(worst[0], worst[4]),
            "epochs": lines,
            "path": path_rows,
        }
