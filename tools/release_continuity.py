"""Automatic publish checks of a candidate panel against the ledger and the live release.

These stand where a human approval stood: a failure stops the run before ``commit`` (the live release stays),
smaller differences are warnings and are listed.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

CENT, DOLLAR = 0.01, 1.0  # account value against the provider's figure: warn, fail
WARN, FAIL = 0.001, 0.01  # unexplained share of the previous value: warn, fail


def read(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8-sig")))


def live_panel(portfolio_root: Path) -> Path:
    """The data directory of the release consumers read now."""

    root = portfolio_root / "control-panel"
    pointer = read(root / "CURRENT.json")
    return root / "generations" / str(pointer["generation_id"]) / "data"


def _base(account: str) -> str:
    return re.sub(r"-s\d+$", "", account)


def _investment(panel: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        r["account_id"]: r
        for r in panel["account_summary"]
        if r["role"] == "INVESTMENT"
    }


def check(
    new: dict[str, Any], old: dict[str, Any], ledger: dict[str, Any], cutoff: str
) -> tuple[list[str], list[str]]:
    fail: list[str] = []
    warn: list[str] = []
    accounts, before = _investment(new), _investment(old)
    old_cutoff = old["account_manifest"]["calculation_cutoff_date"]
    if cutoff < old_cutoff:
        fail.append(f"cutoff {cutoff} is before the live release's {old_cutoff}")

    for account, row in accounts.items():
        name = f"{row['provider']} {row['last_four'] or account}"
        if row["as_of_date"] < cutoff:
            fail.append(f"{name}: value ends {row['as_of_date']}, before {cutoff}")
        seen = [
            float(n["nav"]["value"])
            for n in ledger["nav_observations"]
            if n["account_id"] == account and n["as_of_date"] == row["as_of_date"]
        ]
        if not seen:
            fail.append(f"{name}: no provider-reported value at {row['as_of_date']}")
            continue
        gap = min(abs(float(row["latest_value_usd"]) - v) for v in seen)
        if gap > DOLLAR:
            fail.append(f"{name}: value differs from the provider's by {gap:.2f} USD")
        elif gap > CENT:
            warn.append(f"{name}: value differs from the provider's by {gap:.2f} USD")

    for label, key, field in (
        ("account", "account_summary", "account_id"),
        ("strategy", "strategies", "strategy_id"),
    ):
        for gone in sorted({r[field] for r in old[key]} - {r[field] for r in new[key]}):
            fail.append(f"{label} {gone} was in the live release and is gone")

    for item in new.get("freshness", []):
        if item["blocks_current_consumers"]:
            fail.append(f"source {item['subject_id']} {item['fact_type']}: blocks")
        elif item["required_for_current"] and item["state"] != "FRESH":
            warn.append(
                f"source {item['subject_id']} {item['fact_type']}: {item['state']}"
            )

    # change since the live release = external flows + return, account by account
    flows: dict[str, float] = {}
    for event in new["invested_capital"]["events"]:
        if old_cutoff < event["date"] <= cutoff:
            key = _base(event["account_id"])
            flows[key] = flows.get(key, 0.0) + float(
                event["invested_capital_effect_usd"]
            )

    def ytd(panel: dict[str, Any], account: str) -> dict[str, float]:
        return {
            r["strategy_id"]: float(r["ytd_twr"])
            for r in panel["performance"]
            if _base(r["account_id"]) == account
            and not r.get("effective_end")
            and r.get("ytd_twr") is not None
        }

    for account, row in accounts.items():
        if account not in before:
            warn.append(f"account {account} is new: no change to explain")
            continue
        start = float(before[account]["latest_value_usd"])
        moved = float(row["latest_value_usd"]) - start - flows.get(account, 0.0)
        now, then = ytd(new, account), ytd(old, account)
        same_year = old_cutoff[:4] == cutoff[:4]
        returns = [
            (1 + now[s]) / (1 + (then[s] if same_year else 0.0)) - 1
            for s in now
            if s in then or not same_year
        ] or [0.0]
        # a margin account, or one with retired sleeves, states its own whole-account return:
        # its live sleeves' unlevered returns cannot explain the whole account's change
        whole, was = (
            (r.get("account_basis") or {}).get("figures", {}).get("ytd_twr")
            for r in (row, before[account])
        )
        if whole is not None and (was is not None or not same_year):
            base = float(was) if same_year else 0.0
            returns = [(1 + float(whole)) / (1 + base) - 1]
        # an account holding several sleeves returns something between its sleeves' returns
        low, high = start * min(returns), start * max(returns)
        unexplained = max(low - moved, moved - high, 0.0)
        share = unexplained / max(abs(start), 1000.0)
        text = (
            f"{row['provider']} {row['last_four'] or account}: {unexplained:.2f} USD of the change "
            f"is not explained by returns and flows ({share:.2%})"
        )
        if share > FAIL:
            fail.append(text)
        elif share > WARN:
            warn.append(text)
    return fail, warn


def check_candidate(
    candidate_data: Path, portfolio_root: Path, ledger: Path, cutoff: str
) -> tuple[list[str], list[str]]:
    def panel(data: Path) -> dict[str, Any]:
        value = read(data / "dashboard_data.json")
        health = data / "freshness-health.json"
        value["freshness"] = read(health)["assessments"] if health.is_file() else []
        return value

    return check(
        panel(candidate_data), panel(live_panel(portfolio_root)), read(ledger), cutoff
    )
