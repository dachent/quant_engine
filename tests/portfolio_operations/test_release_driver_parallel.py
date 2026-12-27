"""RUN-TIME #887 and #892: stages of one ``parallel_group`` run at the same time.

The replica ceremony runs beside the real lane (the commit stays gated on both), and the two
browser QA stages read the same candidate side by side. The kill test is a rendezvous: each member
of the group waits for a file only its sibling writes, so one-after-the-other execution deadlocks
(and the member times out) where parallel execution passes.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

import release_driver as driver  # noqa: E402
from test_release_driver import (  # noqa: E402,F401
    _drive,
    _graph,
    _write_stage,
    world,
)

SHIPPED = REPO_ROOT / "ops" / "mvp2-release" / "release-stages.json"

RENDEZVOUS = (
    "import sys,time,pathlib;"
    "mine,theirs=map(pathlib.Path,sys.argv[1:3]);"
    "mine.write_text('here');"
    "end=time.time()+20;"
    "ok=False\n"
    "while time.time()<end and not ok:\n"
    "    ok=theirs.exists();time.sleep(0.05)\n"
    "raise SystemExit(0 if ok else 7)"
)


def _member(name: str, other: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": name,
        "requires": ["first"],
        "parallel_group": "g",
        "outputs": [f"{{cycle}}/{name}.out"],
        "argv": [
            "{python}",
            "-c",
            RENDEZVOUS,
            f"{{cycle}}/{name}.out",
            f"{{cycle}}/{other}.out",
        ],
        **extra,
    }


FIRST = {
    "id": "first",
    "outputs": ["{cycle}/first.txt"],
    "argv": _write_stage("{cycle}/first.txt"),
}


def _state(world: dict[str, Any]) -> dict[str, Any]:  # noqa: F811
    return json.loads((world["cycle"] / driver.STATE_NAME).read_text(encoding="utf-8"))


def test_the_members_of_a_group_run_at_the_same_time_and_both_are_recorded(
    world: dict[str, Any],  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    graph = _graph(world, [FIRST, _member("a", "b"), _member("b", "a")])
    assert _drive(world, graph) == 0
    stages = _state(world)["stages"]
    assert [stages[i]["status"] for i in ("first", "a", "b")] == ["ok"] * 3
    printed = capsys.readouterr().out
    assert "parallel group g: a, b" in printed
    # a later run keeps both, verified from their recorded bytes
    assert _drive(world, graph) == 0


def test_a_group_member_that_fails_fails_the_run_and_the_other_is_still_recorded(
    world: dict[str, Any],  # noqa: F811
) -> None:
    bad = _member("b", "a")
    bad["argv"] = ["{python}", "-c", "raise SystemExit(3)"]
    bad["outputs"] = []
    ok_alone = _member("a", "b")
    ok_alone["argv"] = _write_stage("{cycle}/a.out")
    graph = _graph(world, [FIRST, ok_alone, bad])
    assert _drive(world, graph) == 1
    stages = _state(world)["stages"]
    assert stages["a"]["status"] == "ok" and stages["b"]["status"] == "failed"


def test_a_refusal_of_one_member_starts_no_member(
    world: dict[str, Any],  # noqa: F811
) -> None:
    # b's output is left over from an earlier pass: b refuses, and a must not have run either
    (world["cycle"]).mkdir(parents=True, exist_ok=True)
    (world["cycle"] / "b.out").write_text("old", encoding="utf-8")
    graph = _graph(world, [FIRST, _member("a", "b"), _member("b", "a")])
    assert _drive(world, graph) == 2
    assert not (world["cycle"] / "a.out").exists()
    assert (
        "a" not in _state(world)["stages"]
        or _state(world)["stages"]["a"].get("status") != "ok"
    )


def test_a_stage_alone_in_its_group_runs_like_any_stage(
    world: dict[str, Any],  # noqa: F811
) -> None:
    solo = {**_member("a", "b"), "argv": _write_stage("{cycle}/a.out")}
    graph = _graph(world, [FIRST, solo])
    assert _drive(world, graph) == 0


def test_the_shipped_graph_runs_the_replica_ceremony_beside_the_real_lane() -> None:
    stages = {
        s["id"]: s for s in json.loads(SHIPPED.read_text(encoding="utf-8"))["stages"]
    }
    real, replica = stages["lane-real"], stages["lane-replica"]
    assert real["parallel_group"] == replica["parallel_group"] == "lanes"
    # neither waits for the other; both wait for the replica spec
    assert (
        "lane-replica" not in real["requires"]
        and "lane-real" not in replica["requires"]
    )
    # the commit needs the ceremony receipt AND the real lane, exactly as it did with one stage
    assert set(stages["commit"]["requires"]) == {"lane-real", "lane-replica"}
    assert "replica_receipt" in stages["commit"]["commit_gate"]
    assert "replica_verify" in stages["commit"]["commit_gate"]
    assert "lanes" not in stages
    # the real lane announces the release id while the ceremony runs
    assert real.get("announce_release") is True
    assert "real-lane" in real["argv"] and "ceremony" in replica["argv"]


def test_a_refusal_of_one_member_leaves_the_siblings_leftovers_where_they_are(
    world: dict[str, Any],  # noqa: F811
) -> None:
    # both outputs are left over; with --replace a would be moved aside, but b refuses for another
    # reason (missing input), so nothing may have moved
    world["cycle"].mkdir(parents=True, exist_ok=True)
    (world["cycle"] / "a.out").write_text("old", encoding="utf-8")
    b = _member("b", "a", inputs=["{cycle}/missing.txt"])
    graph = _graph(world, [FIRST, _member("a", "b"), b])
    assert _drive(world, graph, "--only", "first") == 0
    code = driver.main(
        ["run", "--config", str(world["config"]), "--graph", str(graph), "--replace"]
    )
    assert code == 2
    assert (world["cycle"] / "a.out").read_text(encoding="utf-8") == "old"


def test_members_of_a_shipped_group_are_neighbours_and_need_nothing_of_each_other() -> (
    None
):
    stages = json.loads(SHIPPED.read_text(encoding="utf-8"))["stages"]
    groups: dict[str, list[int]] = {}
    for index, stage in enumerate(stages):
        if "parallel_group" in stage:
            groups.setdefault(stage["parallel_group"], []).append(index)
    assert set(groups) == {"implementation", "qa", "findings", "lanes"}
    for indexes in groups.values():
        assert indexes == list(range(indexes[0], indexes[-1] + 1))  # one batch
        members = [stages[index] for index in indexes]
        outputs = [out for member in members for out in member.get("outputs", [])]
        assert len(outputs) == len(set(outputs))
        for member in members:
            needs = json.dumps([member["requires"], member.get("inputs", [])])
            others = [m for m in members if m is not member]
            assert not {m["id"] for m in others} & set(member["requires"])
            for other in others:
                assert not any(out in needs for out in other.get("outputs", []))
    by_id = {stage["id"]: stage for stage in stages}
    assert set(by_id["qa-native"]["requires"]) == {"qa-browser", "qa-interaction"}
    assert by_id["qa-interaction"]["needs_gate"] == ["g2"]
    # the semantic check reads the contract that the spec step writes, so it waits for it
    assert by_id["semantic"]["requires"] == ["pipeline-spec"]
    contract = "{run}/financial-mvp-bound-contract.json"
    assert contract in by_id["pipeline-spec"]["outputs"]
    assert contract in by_id["semantic"]["inputs"]


def test_the_release_note_reads_the_real_lane_so_no_release_runs_the_diagnostics() -> (
    None
):
    stages = json.loads(SHIPPED.read_text(encoding="utf-8"))["stages"]
    by_id = {stage["id"]: stage for stage in stages}
    diagnostics = {
        "preflight",
        "plan",
        "dry-run",
        "findings-panel",
        "findings-targets",
    }
    assert all(by_id[name]["explicit"] is True for name in diagnostics)
    needed, todo = set(), ["commit", "release-note", "post-commit-verify"]
    while todo:
        name = todo.pop()
        if name not in needed:
            needed.add(name)
            todo += by_id[name].get("requires", [])
    assert not needed & diagnostics
    note = by_id["release-note"]
    assert "explicit" not in note
    assert "{lane_real}/findings.1.stdout.log" in note["argv"]
