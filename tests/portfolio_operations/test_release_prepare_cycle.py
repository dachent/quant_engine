"""The mechanical inputs of a cycle come from the previous ones and the cutoff, or are refused."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import release_prepare_cycle as tool  # noqa: E402


def _put(path: Path, value: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = value if isinstance(value, str) else json.dumps(value)
    path.write_text(text, encoding="utf-8")
    return path


def _cycle(tmp: Path) -> tool.Cycle:
    old = tmp / "old"
    manifest = _put(old / "cycle-manifest.json", {"cutoff": "2026-12-18"})
    closes = _put(old / "in" / "c.csv", "date,close\n2026-12-17,1.0000\n")
    pins = _put(old / "in" / "pins.json", [{"symbol": "SH", "path": str(closes)}])
    roles = _put(
        old / "in" / "roles.json",
        {
            "as_of_date": "2026-12-18",
            "sleeve_roles": [
                {
                    "nav_authority": "STATEMENT",
                    "evidence_ref": "e",
                    "admit_windows": [{"end": "2026-12-18"}],
                },
                {"nav_authority": "NONE", "admit_windows": []},
            ],
        },
    )
    run = _put(
        old / "run.json",
        {
            "cycle_manifest": str(manifest),
            "quantbase_position_closes": str(pins),
            "quantbase_rollback": str(_put(old / "r.json", {"fund_title": "F"})),
            "account_roles": str(roles),
        },
    )
    _put(
        tmp / "ev" / "composer_balance" / "r1" / "capture-manifest.json",
        {"captured_on": "2026-12-28"},
    )
    return tool.Cycle(
        argparse.Namespace(
            previous_run=run,
            world=tmp / "new",
            out=None,
            cutoff="2026-12-24",
            evidence_root=tmp / "ev",
            quantbase_csv=tmp / "qb",
            yahoo_stage=tmp / "yahoo",
        )
    )


def _read(cycle: tool.Cycle, name: str) -> object:
    return json.loads((cycle.out / "in" / name).read_text(encoding="utf-8"))


def test_windows_and_closes_move_to_the_cutoff(tmp_path: Path) -> None:
    cycle = _cycle(tmp_path)
    days = ("2026-12-16", "2026-12-17", "2026-12-24", "2026-12-28")
    _put(
        tmp_path / "yahoo" / "x" / "artifacts" / "yahoo-qb-sh-history.json",
        {"rows": [{"Date": d, "Close": 2} for d in days]},
    )
    cycle.account_financing()
    cycle.position_closes()
    roles = _read(cycle, "account-financing-declaration-2026-12-24.json")
    assert roles["as_of_date"] == "2026-12-24"
    assert roles["sleeve_roles"][0]["admit_windows"] == [{"end": "2026-12-24"}]
    assert "captured 2026-12-28" in roles["sleeve_roles"][0]["evidence_ref"]
    text = (cycle.out / "in" / "quantbase-position-closes-SH-20261224.csv").read_text()
    assert text.split()[1:] == ["2026-12-17,2.0000", "2026-12-24,2.0000"]


@pytest.mark.parametrize(("day", "late"), [("2026-12-24", 0), ("2026-12-28", 1)])
def test_trades_after_the_cutoff_are_declared_for_rollback(
    tmp_path: Path, day: str, late: int
) -> None:
    cycle = _cycle(tmp_path)
    _put(
        tmp_path / "qb" / "account_activity.csv",
        f"id,activity_type,symbol,quantity,created_at\n1,order,SH,2,{day}T15:00:00Z\n",
    )
    _put(
        tmp_path / "qb" / "volatis_strategy_rebalance_history.csv",
        f"date,symbol,proportion\n{day},SH,0.5\n",
    )
    cycle.quantbase_rollback()
    value = _read(cycle, "quantbase-rollback-2026-12-24.json")
    assert value["snapshot_day"] == "2026-12-28"
    assert (len(value["activity"]), len(value["rebalances"])) == (late, late)


def test_a_balance_subject_to_interest_is_recorded_not_asked_about(
    tmp_path: Path,
) -> None:
    cycle = _cycle(tmp_path)
    cycle.a.zero_financing = tmp_path / "zf"
    _put(
        tmp_path / "zf" / "p-balances-1.txt",
        "Balance Subject to Interest  $1,250.00\n",
    )
    assert cycle.margin_balances("p", "1")["balance_subject_to_interest"] == "1250.00"


def test_an_output_with_other_content_is_not_overwritten(tmp_path: Path) -> None:
    cycle = _cycle(tmp_path)
    cycle.write("in/a.json", b"1")
    cycle.write("in/a.json", b"1")
    with pytest.raises(tool.PrepareError, match="other content"):
        cycle.write("in/a.json", b"2")


def test_the_capture_driver_bundle_is_pinned_only_with_its_cash_summary(
    tmp_path: Path,
) -> None:
    cycle = _cycle(tmp_path)
    bundle = cycle.world / "kept/dataSchwab/source-runs/refresh-20261224/ingest"
    binding = _put(bundle / "ingest-binding.json", {})
    assert cycle.driver_binding("schwab") == {}  # an older bundle proves nothing
    _put(bundle / "cash-summary.json", {})
    assert cycle.driver_binding("schwab")["driver_binding_path"] == str(binding)


def test_a_wallet_replay_that_does_not_close_is_not_pinned(tmp_path: Path) -> None:
    cycle = _cycle(tmp_path)
    assert cycle.wallet_replays() == []  # no capture run
    run = cycle.world / "dataMatrixport/output/r1"
    _put(
        run / "csv/request_manifest.csv",
        "endpoint,raw_relpath\n/credit/agency/v1/accounts,responses/c.bin\n",
    )
    for name in ("wallet_bills", "wallet_balances", "coverage"):
        _put(run / f"csv/{name}.csv", "a\n1\n")
    _put(run / "raw/responses/c.bin", "{}")
    assert cycle.wallet_replays() == []  # the reader refuses, the cycle goes on
