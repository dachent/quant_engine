"""Turn a gross synthetic sleeve-facts fixture into what the builder now publishes."""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import build_sleeve_account_facts as builder
import sleeve_nav


def net_margin(facts: dict[str, Any]) -> dict[str, Any]:
    pool = facts["perimeter_account"]
    stated = {row["day"]: row for row in pool["days"]}
    days = sorted(
        set(stated) | {row["day"] for s in facts["sleeves"] for row in s["days"]}
    )
    carried = {day: Decimal(0) for day in days}
    for sleeve in facts["sleeves"]:
        sleeve.setdefault(
            "account_id", f"{facts['parent_account_id']}-{sleeve['sleeve_id']}"
        )
        previous = "0"
        for row in sleeve["days"]:
            row.setdefault("event", "")
            row.setdefault("nav_end", row["nav_end_after_alloc"])
            row.setdefault("nav_prev", previous)
            previous = row["nav_end"]
            carried[row["day"]] += Decimal(row["nav_end_after_alloc"])
    zero = Decimal(0)
    figures = {
        day: sleeve_nav.AccountDay(
            day,
            zero,
            carried[day] + Decimal(stated.get(day, {"nav_end": "0"})["nav_end"]),
            zero,
            zero,
            zero,
            zero,
        )
        for day in days
    }
    flows: list[dict[str, Any]] = []
    builder._net_margin_loan(
        facts["sleeves"], flows, carried, figures, days, pool["account_id"]
    )
    for row in pool["days"]:
        day = row["day"]
        row["nav_end"] = str(figures[day].end_nav - carried[day])
        moved = sum(
            (
                Decimal(leg["amount"]) * (1 if leg["class"] == "INTERNAL_IN" else -1)
                for leg in flows
                if leg["event_date"] == day and leg["account_id"] == pool["account_id"]
            ),
            zero,
        )
        row["internal_flow_net"] = str(Decimal(row["internal_flow_net"]) + moved)
    facts.setdefault("flows", []).extend(flows)
    facts["flows"].sort(key=lambda leg: (leg["event_date"], leg["pair_id"]))
    return facts
