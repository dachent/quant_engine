"""Do the published sleeve and epoch values of each account add up to the broker's equity?

For every account and day: the sum of the strategy rows' values (their observation
traces), plus the idle cash the sleeve facts hold outside every sleeve, against the
account NAV the broker states.  Idle cash is never negative: borrowed money belongs to
the sleeves that used it, so a negative pool is a shortfall in them and shows here as a
mismatch.  A mismatch is reported with its amount; nothing is dropped.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from decimal import Decimal
import json
from pathlib import Path
from typing import Any

TOLERANCE = Decimal("0.01")
# Quantbase states one fund's value per account: its ledger NAV is the live fund's
# dashboard, and the vendor's "Total" dashboard is that plus the closed funds (the
# fund-facts builder refuses to build unless they add up).  So only the account's own
# line is comparable with that NAV; the fund lines are held beside it, not inside it.
# the account NAV is one fund's price history, so money in any other fund is outside it
LIVE_FUND_NAV_SOURCE = "_pricehistory.csv"


def parent_of(account_id: str) -> str:
    """``account-<id>`` of ``account-<id>[-<sleeve>]``."""

    return "-".join(str(account_id).split("-")[:2])


def live_fund_accounts(observations: Sequence[Mapping[str, Any]]) -> set[str]:
    """The accounts whose ledger NAV is the live fund alone."""

    return {
        str(item["account_id"])
        for item in observations
        if str(item.get("source_artifact_id", "")).endswith(LIVE_FUND_NAV_SOURCE)
    }


def epoch_values(
    rows: Sequence[Mapping[str, Any]],
    live_fund: set[str] | frozenset[str] = frozenset(),
) -> dict[str, dict[str, Decimal]]:
    """Per parent account and day, the sum of its strategy rows' trace values.

    For a ``live_fund`` account only its own line counts (see above).
    """

    # one account id is one line: an epoch opening on the day its predecessor ends
    # is the same money, not a second holding
    lines: dict[str, dict[str, Decimal]] = {}
    for row in rows:
        links = (row.get("observation_trace") or {}).get("links") or []
        if not links:
            continue
        values = lines.setdefault(str(row["account_id"]), {})
        values.setdefault(
            str(links[0]["start_date"]), Decimal(str(links[0]["base_nav"]))
        )
        values.update(
            {str(item["end_date"]): Decimal(str(item["ending_nav"])) for item in links}
        )
    totals: dict[str, dict[str, Decimal]] = {}
    for account_id, values in lines.items():
        parent = parent_of(account_id)
        if parent in live_fund and account_id != parent:
            continue
        days = totals.setdefault(parent_of(account_id), {})
        for day, value in values.items():
            days[day] = days.get(day, Decimal(0)) + value
    return totals


def capital_gap(facts: Mapping[str, Any]) -> Decimal:
    """Own money of every sleeve ever plus the idle money, less what came from outside.

    Own money is the net of a sleeve's transfers (borrowed money excluded); a closed
    sleeve's is minus what it earned.  Anything but zero means a transfer is one-sided.
    """

    pool = facts["perimeter_account"]
    outside = Decimal(str(pool["opening_nav"])) + sum(
        (Decimal(str(row["external_flow"])) for row in pool["days"]), Decimal(0)
    )
    idle = outside + sum(
        (Decimal(str(row["internal_flow_net"])) for row in pool["days"]), Decimal(0)
    )
    sleeves = sum(
        (
            Decimal(str(row["flow_in"])) + Decimal(str(row["flow_out"]))
            for sleeve in facts["sleeves"]
            for row in sleeve["days"]
        ),
        Decimal(0),
    )
    return sleeves + idle - outside


def facts_rows(facts: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The facts' sleeves as rows with traces, for a build that has no manifest."""

    rows = []
    for sleeve in facts["sleeves"]:
        days = sleeve["days"]
        links = [
            {
                "start_date": before["day"],
                "base_nav": before["nav_end_after_alloc"],
                "end_date": after["day"],
                "ending_nav": after["nav_end_after_alloc"],
            }
            for before, after in zip(days, days[1:] or days, strict=False)
        ]
        rows.append(
            {
                "account_id": sleeve["account_id"],
                "observation_trace": {"links": links},
            }
        )
    return rows


def broker_equity(
    observations: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Decimal]]:
    """Per account and day, the broker NAV of the provider ledger's observations."""

    equity: dict[str, dict[str, Decimal]] = {}
    for item in observations:
        nav = item.get("nav") or {}
        if nav.get("status") == "AVAILABLE":
            equity.setdefault(str(item["account_id"]), {})[str(item["as_of_date"])] = (
                Decimal(str(nav["value"]))
            )
    return equity


def idle_cash(facts: Mapping[str, Any] | None) -> dict[str, dict[str, Decimal]]:
    """The cash no sleeve holds, never below zero, from the sleeve facts."""

    if not facts:
        return {}
    return {
        str(facts["parent_account_id"]): {
            str(row["day"]): max(Decimal(0), Decimal(str(row["nav_end"])))
            for row in facts["perimeter_account"]["days"]
        }
    }


def mismatches(
    rows: Sequence[Mapping[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    facts: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """One entry per account that has a day where the values do not add up."""

    equity, pools = broker_equity(observations), idle_cash(facts)
    found: list[dict[str, Any]] = []
    live_fund = live_fund_accounts(observations)
    for account, days in sorted(epoch_values(rows, live_fund).items()):
        broker = equity.get(account, {})
        gaps = {
            day: value + pools.get(account, {}).get(day, Decimal(0)) - broker[day]
            for day, value in days.items()
            if day in broker
        }
        bad = {day: gap for day, gap in gaps.items() if abs(gap) > TOLERANCE}
        if not bad:
            continue
        worst = max(bad, key=lambda day: abs(bad[day]))
        last = max(bad)
        found.append(
            {
                "account_id": account,
                "days_compared": len(gaps),
                "days_mismatched": len(bad),
                "first_day": min(bad),
                "last_day": last,
                "last_difference_usd": f"{bad[last]:.2f}",
                "largest_day": worst,
                "largest_difference_usd": f"{bad[worst]:.2f}",
            }
        )
    return found


def held_outside(
    rows: Sequence[Mapping[str, Any]], observations: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Money in closed funds that a live-fund account NAV does not include."""

    live_fund = live_fund_accounts(observations)
    funds = epoch_values(
        [row for row in rows if str(row["account_id"]) != parent_of(row["account_id"])]
    )
    found = []
    for account in sorted(live_fund & set(funds)):
        held = {day: value for day, value in funds[account].items() if value}
        if held:
            worst = max(held, key=held.__getitem__)
            found.append(
                {
                    "account_id": account,
                    "first_day": min(held),
                    "last_day": max(held),
                    "largest_day": worst,
                    "largest_usd": f"{held[worst]:.2f}",
                }
            )
    return found


def reconciliation_row(
    found: Sequence[Mapping[str, Any]], outside: Sequence[Mapping[str, Any]] = ()
) -> dict[str, Any]:
    """The panel's reconciliation row: PASS, or WARN with the amount and accounts."""

    largest = max(
        (abs(Decimal(item["largest_difference_usd"])) for item in found),
        default=Decimal(0),
    )
    status = "WARN_SLEEVE_SUM_DIFFERS_FROM_ACCOUNT_EQUITY" if found else "PASS"
    return {
        "check_id": "account-equity-equals-sleeve-sum",
        "status": status,
        "maximum_absolute_difference": f"{largest:.2f}",
        "tolerance": f"{TOLERANCE}",
        "exception_date_count": sum(item["days_mismatched"] for item in found),
        "accounts": list(found),
        "held_outside_account_value": list(outside),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", type=Path, required=True, help="dashboard_data.json")
    parser.add_argument("--provider-ledger", type=Path, required=True)
    parser.add_argument("--sleeve-facts", type=Path)
    args = parser.parse_args(argv)

    def load(path: Path) -> Any:
        return json.loads(path.read_text(encoding="utf-8"))

    rows = load(args.panel)["account_manifest"]["rows"]
    observations = load(args.provider_ledger)["nav_observations"]
    result = reconciliation_row(
        mismatches(
            rows,
            observations,
            load(args.sleeve_facts) if args.sleeve_facts else None,
        ),
        held_outside(rows, observations),
    )
    print(json.dumps(result, indent=1))
    return 0 if result["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
