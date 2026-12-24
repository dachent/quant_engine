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


def _ended_reach() -> dict[str, str]:
    """Strategy id and history series id to the last weekday of the ended strategy."""

    ends: dict[str, list[str | None]] = {}
    for row in json.loads(_CROSSWALK.read_bytes())["rows"]:
        if row["product_epoch_disposition"] == "INCLUDED_PRODUCT_EPOCH":
            ends.setdefault(row["strategy_id"], []).append(row["effective_end"])
    series = {
        row["strategy_id"]: row.get("history_series_id")
        for row in json.loads(_PRODUCT.read_bytes())["strategies"]
    }
    reach: dict[str, str] = {}
    for strategy_id, values in ends.items():
        if any(value is None for value in values):
            continue
        day = date.fromisoformat(max(str(value) for value in values))
        while day.weekday() >= 5:
            day -= timedelta(days=1)
        for key in (strategy_id, series.get(strategy_id)):
            if key:
                reach[key] = day.isoformat()
    return reach


def expected_end(key: str, common_end: str) -> str:
    """The date a series must end: the common end, or its own earlier ended reach."""

    return min(_ended_reach().get(key, common_end), common_end)


def bounding_keys(dates_by_key: Mapping[str, Iterable[date | str]]) -> list[str]:
    """The keys (strategy or series ids) whose dates bound the common complete date."""

    reach = _ended_reach()
    keys = [
        key
        for key, days in dates_by_key.items()
        if key not in reach or max(map(str, days), default="") < reach[key]
    ]
    return keys or list(dates_by_key)
