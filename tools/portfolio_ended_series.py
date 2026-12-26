"""An ended strategy is reported through its end and does not bound the common date.

A strategy is ended when every included epoch of the current-epoch crosswalk has an
``effective_end``.  Its series stops limiting the latest common date only when it
really reaches the last weekday of that end; one that stops short still limits.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, timedelta
import json
from pathlib import Path

_CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
_CROSSWALK = _CONTRACTS / "account-strategy-current-epoch-crosswalk-v1.json"
_PRODUCT = _CONTRACTS / "portfolio-financial-mvp-source-v1.json"


def _ended_windows() -> dict[str, tuple[str, str]]:
    """Ended strategy id or series id to its last weekday and its effective end."""

    ends: dict[str, list[str | None]] = {}
    for row in json.loads(_CROSSWALK.read_bytes())["rows"]:
        if row["product_epoch_disposition"] == "INCLUDED_PRODUCT_EPOCH":
            ends.setdefault(row["strategy_id"], []).append(row["effective_end"])
    series = {
        row["strategy_id"]: row.get("history_series_id")
        for row in json.loads(_PRODUCT.read_bytes())["strategies"]
    }
    windows: dict[str, tuple[str, str]] = {}
    for strategy_id, values in ends.items():
        if any(value is None for value in values):
            continue
        end = date.fromisoformat(max(str(value) for value in values))
        day = end
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        for key in (strategy_id, series.get(strategy_id)):
            if key:
                windows[key] = (day.isoformat(), end.isoformat())
    return windows


def admitted_account_ids() -> set[str]:
    """Accounts of every admitted epoch, ended ones included."""

    return {
        row["account_id"]
        for row in json.loads(_CROSSWALK.read_bytes())["rows"]
        if row["product_epoch_disposition"] == "INCLUDED_PRODUCT_EPOCH"
    }


def last_weekday(key: str) -> str | None:
    """The last weekday of an ended strategy or series; None while it is active."""

    window = _ended_windows().get(key)
    return window[0] if window else None


def ends_properly(key: str, observed_end: str, common_end: str) -> bool:
    """A series ends at the common end, or inside its own earlier ended window."""

    window = _ended_windows().get(key)
    if window is None or window[0] >= common_end:
        return observed_end == common_end
    return window[0] <= observed_end <= min(window[1], common_end)


def bounding_keys(dates_by_key: Mapping[str, Iterable[date | str]]) -> list[str]:
    """The keys (strategy or series ids) whose dates bound the common complete date."""

    windows = _ended_windows()
    keys = [
        key
        for key, days in dates_by_key.items()
        if key not in windows or max(map(str, days), default="") < windows[key][0]
    ]
    return keys or list(dates_by_key)
