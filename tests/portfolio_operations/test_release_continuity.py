"""The automatic publish checks that stand where a human approval stood."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

import release_continuity
import release_driver as driver

REPO = Path(__file__).resolve().parents[2]


def _panel(value: str, cutoff: str, ytd: str) -> dict[str, Any]:
    return {
        "account_manifest": {"calculation_cutoff_date": cutoff},
        "account_summary": [
            {
                "account_id": "a",
                "as_of_date": cutoff,
                "last_four": "1234",
                "latest_value_usd": value,
                "provider": "P",
                "role": "INVESTMENT",
            }
        ],
        "strategies": [{"strategy_id": "s"}],
        "freshness": [],
        "invested_capital": {"events": []},
        "performance": [
            {
                "account_id": "a",
                "strategy_id": "s",
                "effective_end": None,
                "ytd_twr": ytd,
            }
        ],
    }


def _run(new: dict[str, Any], nav: str = "11100") -> tuple[list[str], list[str]]:
    old = _panel("10000", "2026-12-18", "0")
    ledger = {
        "nav_observations": [
            {"account_id": "a", "as_of_date": "2026-12-24", "nav": {"value": nav}}
        ]
    }
    return release_continuity.check(new, old, ledger, "2026-12-24")


def test_a_change_explained_by_returns_and_flows_passes() -> None:
    new = _panel("11100", "2026-12-24", "0.01")
    new["invested_capital"]["events"] = [
        {
            "account_id": "a-s2",
            "date": "2026-12-21",
            "invested_capital_effect_usd": "1000",
        }
    ]
    assert _run(new) == ([], [])


def test_unexplained_change_wrong_value_and_disappearance_fail() -> None:
    new = _panel("11100", "2026-12-24", "0.01")
    fail, _ = _run(new, nav="11000")
    assert any("differs from the provider" in line for line in fail)
    assert any("not explained" in line for line in fail)
    gone = copy.deepcopy(new)
    gone["account_summary"], gone["strategies"] = [], []
    fail, _ = _run(gone)
    assert [line.split()[0] for line in fail] == ["account", "strategy"]


def test_a_source_short_of_the_cutoff_fails_and_a_small_difference_warns() -> None:
    new = _panel("10150", "2026-12-24", "0.01")
    fail, warn = _run(new, nav="10150.50")
    assert fail == [] and len(warn) == 2
    new["account_summary"][0]["as_of_date"] = "2026-12-23"
    assert any("before 2026-12-24" in line for line in _run(new, nav="10150")[0])


def test_the_drive_hands_the_commit_gate_its_own_release_id_and_commit_needs_g2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = json.loads(
        (REPO / "ops/mvp2-release/release-stages.json").read_text("utf-8")
    )
    stages = {s["id"]: s for s in graph["stages"]}
    needed, todo = set(), ["commit"]
    while todo:
        stage = stages[todo.pop()]
        needed.update(stage.get("needs_gate", []))
        todo.extend(stage.get("requires", []))
    assert "g2" in needed  # the gate that now carries the continuity checks

    calls: list[list[str]] = []

    class Fake:
        def stage_ids(self) -> list[str]:
            return ["lane-real", "commit"]

        def stage(self, _: str) -> dict[str, Any]:
            return {}

        def derive(self, name: str) -> str:
            return f"derived-{name}"

    monkeypatch.setattr(driver, "load_run", lambda *a, **k: Fake())
    monkeypatch.setattr(driver, "_select", lambda *a: ["lane-real", "commit"])
    monkeypatch.setattr(driver, "main", lambda argv: calls.append(argv) or 0)
    assert driver.drive(tmp_path / "run.json", "commit", None) == 0
    assert [c[c.index("--through") + 1] for c in calls] == ["lane-real", "commit"]
    assert calls[-1][-2:] == ["--confirm-release-id", "derived-release_id"]


def test_an_account_with_its_own_return_is_explained_by_it_not_by_its_sleeve() -> None:
    new = _panel("11420", "2026-12-24", "0.01")
    assert _run(new, nav="11420")[0]  # the sleeve's 1% leaves 3.2% unexplained
    new["account_summary"][0]["account_basis"] = {"figures": {"ytd_twr": "0.142"}}
    old = _panel("10000", "2026-12-18", "0")
    old["account_summary"][0]["account_basis"] = {"figures": {"ytd_twr": "0"}}
    ledger = {
        "nav_observations": [
            {"account_id": "a", "as_of_date": "2026-12-24", "nav": {"value": "11420"}}
        ]
    }
    assert release_continuity.check(new, old, ledger, "2026-12-24") == ([], [])
