"""RELEASE-DRIVER-001: the driver refuses stale, leftover, wrong-generation and moved-repository states."""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

import release_cycle_manifest  # noqa: E402
import release_driver as driver  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.email=t@example.test", "-c", "user.name=t", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Any]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "tracked.txt").write_text("a\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-q", "-m", "frozen")
    cycle = tmp_path / "cycle"
    run = tmp_path / "run"
    (run / "stages" / "ledger" / "generations" / "L1").mkdir(parents=True)
    (run / "stages" / "panel").mkdir(parents=True)
    (run / "stages" / "panel" / "CURRENT.json").write_text(
        '{"generation_id": "P1"}', encoding="utf-8"
    )
    config = {
        "repo_root": str(repo),
        "python": sys.executable,
        "cycle": str(cycle),
        "run": str(run),
        "code_commit": _git(repo, "rev-parse", "HEAD"),
        "mode": "release",
        "ceremony": "full",
    }
    config_path = tmp_path / "run.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return {
        "repo": repo,
        "cycle": cycle,
        "run": run,
        "config": config_path,
        "tmp": tmp_path,
    }


def _write_stage(out: str, text: str = "x") -> list[str]:
    return ["{python}", "-c", f"import sys;open(sys.argv[1],'w').write({text!r})", out]


def _graph(world: dict[str, Any], stages: list[dict[str, Any]], **extra: Any) -> Path:
    graph = {
        "schema_version": 1,
        "required_python": f"{sys.version_info.major}.{sys.version_info.minor}",
        "paths": {},
        "derive": {},
        "stages": stages,
        **extra,
    }
    path = world["tmp"] / "graph.json"
    path.write_text(json.dumps(graph), encoding="utf-8")
    return path


def _drive(world: dict[str, Any], graph: Path, *args: str) -> int:
    return driver.main(
        ["run", "--config", str(world["config"]), "--graph", str(graph), *args]
    )


CHAIN = [
    {
        "id": "one",
        "outputs": ["{cycle}/one.txt"],
        "argv": _write_stage("{cycle}/one.txt", "1"),
    },
    {
        "id": "two",
        "requires": ["one"],
        "outputs": ["{cycle}/two.txt"],
        "argv": _write_stage("{cycle}/two.txt", "2"),
    },
]


def test_runs_in_order_records_state_and_keeps_completed_stages(
    world: dict[str, Any],
) -> None:
    graph = _graph(world, CHAIN)
    assert _drive(world, graph) == 0
    state = json.loads((world["cycle"] / driver.STATE_NAME).read_text(encoding="utf-8"))
    assert [state["stages"][name]["status"] for name in ("one", "two")] == ["ok", "ok"]
    assert (
        state["stages"]["one"]["code_commit"]
        == json.loads(world["config"].read_text())["code_commit"]
    )
    # a second invocation neither reruns nor refuses completed stages
    assert _drive(world, graph) == 0


def test_exit_code_decides_not_log_text(world: dict[str, Any]) -> None:
    noisy_but_ok = [
        "{python}",
        "-c",
        "print('CHAIN_B_FAIL tail2'); open(__import__('sys').argv[1],'w').write('x')",
        "{cycle}/a.txt",
    ]
    failing = ["{python}", "-c", "raise SystemExit(3)"]
    graph = _graph(
        world,
        [
            {"id": "noisy", "outputs": ["{cycle}/a.txt"], "argv": noisy_but_ok},
            {"id": "bad", "requires": ["noisy"], "argv": failing},
            {
                "id": "never",
                "requires": ["bad"],
                "outputs": ["{cycle}/never.txt"],
                "argv": _write_stage("{cycle}/never.txt"),
            },
        ],
    )
    assert _drive(world, graph) == 1
    state = json.loads((world["cycle"] / driver.STATE_NAME).read_text(encoding="utf-8"))
    assert state["stages"]["noisy"]["status"] == "ok"
    assert (
        state["stages"]["bad"]["status"] == "failed"
        and state["stages"]["bad"]["rc"] == 3
    )
    assert (
        "never" not in state["stages"] and not (world["cycle"] / "never.txt").exists()
    )


def test_refuses_a_dirty_or_moved_repository(world: dict[str, Any]) -> None:
    graph = _graph(world, CHAIN)
    (world["repo"] / "tracked.txt").write_text("edited\n", encoding="utf-8")
    assert _drive(world, graph) == 2
    assert not (world["cycle"] / "one.txt").exists()
    _git(world["repo"], "checkout", "-q", "--", "tracked.txt")
    (world["repo"] / "tracked.txt").write_text("b\n", encoding="utf-8")
    _git(world["repo"], "commit", "-q", "-am", "moved")
    assert _drive(world, graph) == 2


def test_a_stage_that_dirties_the_repository_fails(world: dict[str, Any]) -> None:
    dirty = [
        "{python}",
        "-c",
        "import sys;open(sys.argv[1],'w').write('z')",
        "{repo_root}/tracked.txt",
    ]
    graph = _graph(world, [{"id": "dirty", "argv": dirty}])
    assert _drive(world, graph) == 1


def test_refuses_leftover_outputs_from_an_earlier_pass_and_replace_moves_them_aside(
    world: dict[str, Any],
) -> None:
    world["cycle"].mkdir()
    leftover = world["cycle"] / "one.txt"
    leftover.write_text("pass-20", encoding="utf-8")
    graph = _graph(world, CHAIN)
    assert _drive(world, graph) == 2
    assert leftover.read_text(encoding="utf-8") == "pass-20"
    assert _drive(world, graph, "--replace") == 0
    assert leftover.read_text(encoding="utf-8") == "1"
    assert [
        p.read_text(encoding="utf-8") for p in world["cycle"].glob("one.txt.prev-*")
    ] == ["pass-20"]


def test_refuses_a_stage_whose_required_output_changed_after_it_was_produced(
    world: dict[str, Any],
) -> None:
    graph = _graph(world, CHAIN)
    assert _drive(world, graph, "--through", "one") == 0
    (world["cycle"] / "one.txt").write_text("edited by another pass", encoding="utf-8")
    assert _drive(world, graph) == 2
    assert not (world["cycle"] / "two.txt").exists()


def test_refuses_a_required_stage_that_ran_at_another_code_identity(
    world: dict[str, Any],
) -> None:
    graph = _graph(world, CHAIN)
    assert _drive(world, graph, "--through", "one") == 0
    state_path = world["cycle"] / driver.STATE_NAME
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["stages"]["one"]["code_commit"] = "0" * 40
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert _drive(world, graph) == 2


def test_refuses_a_generation_that_is_not_the_one_the_run_produced(
    world: dict[str, Any],
) -> None:
    spec = world["tmp"] / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "nodes": [
                    {
                        "kind": "GENERATION",
                        "root_id": "panel",
                        "generation_id": "OLD85d0e609",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    stages = [
        {
            "id": "findings",
            "assert_equal": [["{panel_gid}", "{spec_panel_gid}"]],
            "outputs": ["{cycle}/f.txt"],
            "argv": _write_stage("{cycle}/f.txt"),
        }
    ]
    derive = {
        "panel_gid": {
            "json_field": ["{run}/stages/panel/CURRENT.json", "generation_id"]
        },
        "spec_panel_gid": {"spec_node_field": [str(spec), "panel", "generation_id"]},
    }
    assert _drive(world, _graph(world, stages, derive=derive)) == 2
    assert not (world["cycle"] / "f.txt").exists()
    spec.write_text(
        json.dumps(
            {
                "nodes": [
                    {"kind": "GENERATION", "root_id": "panel", "generation_id": "P1"}
                ]
            }
        ),
        encoding="utf-8",
    )
    assert _drive(world, _graph(world, stages, derive=derive)) == 0


def test_a_derived_id_needs_exactly_one_entry(world: dict[str, Any]) -> None:
    (world["run"] / "stages" / "ledger" / "generations" / "L2").mkdir()
    stages = [{"id": "s", "argv": ["{python}", "-c", "pass", "{ledger_id}"]}]
    derive = {"ledger_id": {"single_dir": "{run}/stages/ledger/generations"}}
    assert _drive(world, _graph(world, stages, derive=derive)) == 2


def test_a_check_that_cannot_derive_its_id_fails_the_stage_with_its_log(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    derive = {"made": {"single_dir": "{cycle}/absent"}}
    stage = {
        "id": "held",
        "argv": ["{python}", "-c", "raise SystemExit(1)"],
        "expect_rc": 1,
        "checks": [{"exists": "{made}/result"}],
    }
    assert _drive(world, _graph(world, [stage], derive=derive)) == 1
    assert "log:" in capsys.readouterr().err
    state = json.loads((world["cycle"] / driver.STATE_NAME).read_text(encoding="utf-8"))
    assert state["stages"]["held"]["status"] == "failed"


def test_json_check_failure_fails_the_stage(world: dict[str, Any]) -> None:
    write = [
        "{python}",
        "-c",
        "import sys;open(sys.argv[1],'w').write('{\"ready\": false}')",
        "{cycle}/plan.json",
    ]
    stage = {
        "id": "plan",
        "outputs": ["{cycle}/plan.json"],
        "argv": write,
        "checks": [{"json": "{cycle}/plan.json", "path": "ready", "equals": True}],
    }
    assert _drive(world, _graph(world, [stage])) == 1


def _pointer_world(world: dict[str, Any]) -> Path:
    root = world["tmp"] / "roots" / "r"
    root.mkdir(parents=True)
    (root / "CURRENT.json").write_text('{"generation_id": "G0"}', encoding="utf-8")
    coordination = world["tmp"] / "coord"
    (coordination / "releases").mkdir(parents=True)
    spec = world["tmp"] / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "coordination_root": str(coordination),
                "roots": {"r": str(root)},
                "companions": [],
            }
        ),
        encoding="utf-8",
    )
    return spec


def _dry_run_stage(code: str, spec: Path) -> dict[str, Any]:
    return {
        "id": "dry",
        "pointers_unchanged": str(spec),
        "snapshot_to": "{cycle}/after.json",
        "outputs": ["{cycle}/execute.json", "{cycle}/after.json"],
        "stdout_to": "{cycle}/execute.json",
        "argv": ["{python}", "-c", code, str(spec)],
    }


def test_dry_run_may_prepare_its_own_release_but_not_move_a_pointer(
    world: dict[str, Any],
) -> None:
    spec = _pointer_world(world)
    prepare = (
        "import json,sys,pathlib;"
        "s=json.load(open(sys.argv[1]));"
        "pathlib.Path(s['coordination_root'],'releases','R1').mkdir();"
        "print(json.dumps({'release_id':'R1'}))"
    )
    assert _drive(world, _graph(world, [_dry_run_stage(prepare, spec)])) == 0
    assert (world["cycle"] / "after.json").is_file()


def test_dry_run_that_moves_a_pointer_fails(world: dict[str, Any]) -> None:
    spec = _pointer_world(world)
    move = (
        "import json,sys,pathlib;"
        "s=json.load(open(sys.argv[1]));"
        "pathlib.Path(s['roots']['r'],'CURRENT.json').write_text('{\"generation_id\": \"G1\"}');"
        "print(json.dumps({'release_id':'R1'}))"
    )
    assert _drive(world, _graph(world, [_dry_run_stage(move, spec)])) == 1
    assert not (world["cycle"] / "after.json").exists()


def test_dry_run_that_prepares_another_release_fails(world: dict[str, Any]) -> None:
    spec = _pointer_world(world)
    stranger = (
        "import json,sys,pathlib;"
        "s=json.load(open(sys.argv[1]));"
        "pathlib.Path(s['coordination_root'],'releases','OTHER').mkdir();"
        "print(json.dumps({'release_id':'R1'}))"
    )
    assert _drive(world, _graph(world, [_dry_run_stage(stranger, spec)])) == 1


def _provider_graph(world: dict[str, Any], roots: list[str]) -> Path:
    stage = {
        "id": "provider-generations",
        "builtin": "provider_generations",
        "outputs": ["{cycle}/pg.json"],
    }
    return _graph(
        world,
        [stage],
        provider_roots=roots,
        provider_run_sources={"epoch-manifest": "{run}/ep"},
    )


def _config(world: dict[str, Any], **extra: Any) -> None:
    config = json.loads(world["config"].read_text(encoding="utf-8"))
    config.update(extra)
    world["config"].write_text(json.dumps(config), encoding="utf-8")


def test_provider_generations_is_generated_complete_and_refuses_gaps(
    world: dict[str, Any],
) -> None:
    alpaca = world["tmp"] / "alpaca"
    alpaca.mkdir()
    (world["run"] / "ep").mkdir()
    graph = _provider_graph(world, ["provider-alpaca", "epoch-manifest"])
    _config(world, provider_sources={"provider-alpaca": str(alpaca)})
    assert _drive(world, graph) == 0
    rows = json.loads((world["cycle"] / "pg.json").read_text(encoding="utf-8"))
    assert [row["root_id"] for row in rows] == ["provider-alpaca", "epoch-manifest"]
    # a bound root with no source, a missing directory and an unbound extra all refuse
    _config(world, provider_sources={})
    assert _drive(world, graph, "--only", "provider-generations", "--replace") == 2
    _config(world, provider_sources={"provider-alpaca": str(world["tmp"] / "absent")})
    assert _drive(world, graph, "--only", "provider-generations", "--replace") == 2
    _config(
        world,
        provider_sources={
            "provider-alpaca": str(alpaca),
            "provider-extra": str(alpaca),
        },
    )
    assert _drive(world, graph, "--only", "provider-generations", "--replace") == 2


def _ledger_world(
    world: dict[str, Any],
    catalog_id: str,
    *,
    ledger_root: Path | None = None,
    cycle_root: Path | None = None,
    cycle_dir: Path | None = None,
) -> Path:
    """A ledger spec, a resolved cycle and the staged ledger catalog for one provider generation.

    ``ledger_root`` is the provider root the ledger spec names, ``cycle_root`` the one the resolved
    cycle names (the cycle manifest's), ``cycle_dir`` the resolved generation directory.
    """

    root = world["tmp"] / "alpaca-root"
    (root / "generations" / "G1").mkdir(parents=True, exist_ok=True)
    ledger_root = ledger_root or root
    cycle_root = cycle_root or root
    cycle_dir = cycle_dir or cycle_root / "generations" / "G1"
    cycle_dir.mkdir(parents=True, exist_ok=True)
    spec = {
        "providers": {
            "alpaca": {
                "root": str(ledger_root),
                "generation_id": "G1",
                "manifest_sha256": "a" * 64,
            }
        }
    }
    resolved = {
        "schema_version": release_cycle_manifest.RESOLVED_VERSION,
        "providers": {
            "alpaca": {
                "root": cycle_root.as_posix(),
                "generation_id": "G1",
                "generation_dir": cycle_dir.as_posix(),
                "manifest_sha256": "a" * 64,
            }
        },
    }
    world["cycle"].mkdir(parents=True, exist_ok=True)
    (world["cycle"] / "ledger-spec.json").write_text(json.dumps(spec), encoding="utf-8")
    (world["cycle"] / "resolved-cycle.json").write_text(
        json.dumps(resolved), encoding="utf-8"
    )
    ledger = world["run"] / "stages" / "ledger" / "generations" / "L1"
    (ledger / "provider-ledger.json").write_text(
        json.dumps(
            {
                "provider_generations": [
                    {"provider_id": "alpaca", "generation_id": catalog_id}
                ]
            }
        ),
        encoding="utf-8",
    )
    return _graph(
        world,
        [
            {
                "id": "provider-generations",
                "builtin": "provider_generations",
                "config_inputs": {
                    "provider_sources": {
                        "from_ledger": [
                            "{cycle}/ledger-spec.json",
                            "{resolved_cycle}",
                            "{ledger_catalog}",
                        ]
                    }
                },
                "outputs": ["{cycle}/pg.json"],
            }
        ],
        provider_roots=["provider-alpaca", "epoch-manifest"],
        provider_run_sources={"epoch-manifest": "{run}/ep"},
        paths={
            "ledger_catalog": "{run}/stages/ledger/generations/{ledger_id}/provider-ledger.json",
            "resolved_cycle": "{cycle}/resolved-cycle.json",
        },
        derive={"ledger_id": {"single_dir": "{run}/stages/ledger/generations"}},
    )


def _from_ledger(world: dict[str, Any], graph: Path) -> int:
    _config(world, provider_sources="from_ledger")
    return _drive(world, graph, "--only", "provider-generations", "--replace")


def test_provider_sources_are_derived_from_the_cycle_manifest_roots(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    _config(world, provider_sources="from_ledger")
    assert _drive(world, graph) == 0
    rows = json.loads((world["cycle"] / "pg.json").read_text(encoding="utf-8"))
    assert rows[0] == {
        "root_id": "provider-alpaca",
        "source_dir": str(world["tmp"] / "alpaca-root" / "generations" / "G1"),
    }
    assert rows[1]["root_id"] == "epoch-manifest"


def test_a_cycle_directory_root_and_a_data_root_are_both_declared_by_the_manifest(
    world: dict[str, Any],
) -> None:
    """A provider staged in the cycle directory and one whose bytes live in the data root are both
    declared by the manifest's root key; neither needs a per-run override."""

    (world["run"] / "ep").mkdir()
    in_cycle = world["cycle"] / "ibkr-like"
    in_data = world["tmp"] / "data" / "data-ibkr-like"
    for place in (in_cycle, in_data):
        graph = _ledger_world(world, "G1", ledger_root=place, cycle_root=place)
        assert _from_ledger(world, graph) == 0
        rows = json.loads((world["cycle"] / "pg.json").read_text(encoding="utf-8"))
        assert rows[0]["source_dir"] == str(place / "generations" / "G1")
        (world["cycle"] / "pg.json").unlink()


def test_a_ledger_spec_root_that_is_not_the_cycle_manifest_root_is_refused(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """The ibkr-style disagreement: the ledger was staged from the cycle directory while the
    manifest names the data root (the retained hand cycle bound one and staged the other)."""

    (world["run"] / "ep").mkdir()
    graph = _ledger_world(
        world,
        "G1",
        ledger_root=world["cycle"] / "ibkr-like",
        cycle_root=world["tmp"] / "data" / "data-ibkr-like",
    )
    assert _from_ledger(world, graph) == 2
    assert "is not the cycle manifest root" in capsys.readouterr().err
    assert not (world["cycle"] / "pg.json").exists()


def test_a_kept_provider_generations_stage_is_refused_when_its_derivation_inputs_changed(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    _config(world, provider_sources="from_ledger")
    assert _drive(world, graph) == 0
    state = json.loads((world["cycle"] / driver.STATE_NAME).read_text(encoding="utf-8"))
    recorded = state["stages"]["provider-generations"]["inputs"]
    assert {Path(path).name for path in recorded} == {
        "ledger-spec.json",
        "resolved-cycle.json",
        "provider-ledger.json",
    }
    # unchanged inputs: the completed stage is kept; any changed input refuses the resume
    assert _drive(world, graph) == 0
    resolved = world["cycle"] / "resolved-cycle.json"
    resolved.write_text(resolved.read_text(encoding="utf-8") + " ", encoding="utf-8")
    assert _drive(world, graph) == 2


def test_an_explicit_map_records_no_derivation_inputs(world: dict[str, Any]) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    explicit = world["tmp"] / "typed" / "G1"
    explicit.mkdir(parents=True)
    _config(world, provider_sources={"provider-alpaca": str(explicit)})
    assert _drive(world, graph) == 0
    state = json.loads((world["cycle"] / driver.STATE_NAME).read_text(encoding="utf-8"))
    assert state["stages"]["provider-generations"]["inputs"] == {}


def test_derived_sources_refuse_when_the_ledger_catalog_admitted_another_generation(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "OTHER")
    _config(world, provider_sources="from_ledger")
    assert _drive(world, graph) == 2


def _edit_resolved(world: dict[str, Any], **changes: Any) -> None:
    path = world["cycle"] / "resolved-cycle.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    document["providers"]["alpaca"].update(changes)
    path.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize(
    "changes",
    [
        {"generation_id": "G2"},
        {"manifest_sha256": "b" * 64},
    ],
)
def test_derived_sources_refuse_a_resolved_cycle_that_names_another_generation(
    world: dict[str, Any], changes: dict[str, Any]
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    _edit_resolved(world, **changes)
    assert _from_ledger(world, graph) == 2


def test_derived_sources_refuse_a_directory_that_is_not_inside_its_provider_root(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    elsewhere = world["tmp"] / "elsewhere" / "generations" / "G1"
    graph = _ledger_world(world, "G1", cycle_dir=elsewhere)
    assert _from_ledger(world, graph) == 2
    # a directory named for another generation is refused even inside the root
    other = world["tmp"] / "alpaca-root" / "generations" / "G9"
    graph = _ledger_world(world, "G1", cycle_dir=other)
    assert _from_ledger(world, graph) == 2


def test_derived_sources_refuse_a_generation_directory_linked_out_of_its_root(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    target = world["tmp"] / "outside-copy"
    target.mkdir()
    link = world["tmp"] / "alpaca-root" / "generations" / "G1"
    link.rmdir()
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    assert _from_ledger(world, graph) == 2


def test_derived_sources_need_a_resolved_cycle_of_the_right_shape(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    resolved = world["cycle"] / "resolved-cycle.json"
    resolved.write_text(
        json.dumps({"schema_version": "other", "providers": {}}), encoding="utf-8"
    )
    assert _from_ledger(world, graph) == 2
    resolved.unlink()
    assert _from_ledger(world, graph) == 2
    graph = _ledger_world(world, "G1")
    document = json.loads(resolved.read_text(encoding="utf-8"))
    document["providers"] = {}
    resolved.write_text(json.dumps(document), encoding="utf-8")
    assert _from_ledger(world, graph) == 2


def test_derived_sources_need_the_graph_to_name_the_resolved_cycle(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    document = json.loads(graph.read_text(encoding="utf-8"))
    del document["paths"]["resolved_cycle"]
    graph.write_text(json.dumps(document), encoding="utf-8")
    assert _from_ledger(world, graph) == 2


def test_the_per_run_override_is_retired_in_every_mode(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    copy_dir = world["tmp"] / "real" / "generations" / "G1"
    copy_dir.mkdir(parents=True)
    overrides = {"provider-alpaca": str(copy_dir)}
    _config(world, provider_sources="from_ledger", real_root_overrides=overrides)
    assert _drive(world, graph, "--only", "provider-generations", "--replace") == 2
    assert "real_root_overrides is retired" in capsys.readouterr().err
    _config(
        world,
        provider_sources={"provider-alpaca": str(copy_dir)},
        real_root_overrides=overrides,
    )
    assert _drive(world, graph, "--only", "provider-generations", "--replace") == 2


def test_the_explicit_provider_sources_map_does_not_need_a_resolved_cycle(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    (world["cycle"] / "resolved-cycle.json").unlink()
    explicit = world["tmp"] / "typed" / "G1"
    explicit.mkdir(parents=True)
    _config(world, provider_sources={"provider-alpaca": str(explicit)})
    assert _drive(world, graph, "--only", "provider-generations", "--replace") == 0


def test_a_provider_sources_string_other_than_from_ledger_is_refused(
    world: dict[str, Any],
) -> None:
    (world["run"] / "ep").mkdir()
    graph = _ledger_world(world, "G1")
    _config(world, provider_sources="typo")
    assert _drive(world, graph) == 2


def test_the_shipped_graph_is_self_consistent() -> None:
    graph = json.loads(
        (REPO_ROOT / "ops" / "mvp2-release" / "release-stages.json").read_text(
            encoding="utf-8"
        )
    )
    ids = [stage["id"] for stage in graph["stages"]]
    assert len(ids) == len(set(ids))
    assert graph["paths"]["resolved_cycle"] == "{cycle}/resolved-cycle.json"
    derivation = next(s for s in graph["stages"] if s["id"] == "provider-generations")
    assert derivation["config_inputs"] == {
        "provider_sources": {
            "from_ledger": [
                "{cycle}/ledger-spec.json",
                "{resolved_cycle}",
                "{ledger_catalog}",
            ]
        }
    }
    config_keys = set()
    known = set(graph["paths"]) | set(graph["derive"])

    def placeholders(value: object) -> set[str]:
        found = set(re.findall(r"\{([A-Za-z_]\w*)\}", json.dumps(value)))
        # the two names a for_each group binds are not run configuration; the map it reads is
        found -= {"each_key", "each_value"}
        found |= set(re.findall(r'"for_each": "(\w+)"', json.dumps(value)))
        return found

    for name in list(graph["paths"].values()) + list(graph["derive"].values()):
        config_keys |= placeholders(name) - known
    for position, stage in enumerate(graph["stages"]):
        for required in stage.get("requires", []):
            assert required in ids[:position], (
                f"{stage['id']} requires {required} out of order"
            )
        config_keys |= placeholders(stage) - known
        if "builtin" not in stage:
            assert stage["argv"][0] in ("{python}", "{node}")
    config_keys |= placeholders(graph["provider_run_sources"]) - known
    config_keys.remove("config_file")  # the driver supplies this one itself
    assert config_keys == {
        "python",
        "repo_root",
        "release_warnings",
        "cycle",
        "run",
        "qa",
        "pipeline_id",
        "history_store",
        "expect_superseded",
        "build_portfolio_root",
        "portfolio_root",
        "retained_cache_root",
        "requested_as_of",
        "evidence_dest",
        "node",
        "identity_scheme",
        "workspace_root",
        "evaluated_on",
        "selected_inputs",
        "preparation_spec",
        "playwright_module",
        "playwright_executable",
        "source_workspace",
        "replica_workspace",
        "code_commit",
        "retire_ticket",  # release_preflight retire-stale (sprint-qc-upfront)
        "retained_cache_base",
        "disclosure_inputs",
        "candidate_commit",
        "base_ref",
        "coordination_root",
        "calendar_authority",
        "calendar_authority_sha256",
        # staging group (docs/release-driver.md, "Staging group")
        "cycle_manifest",
        "cycle_manifest_sha256",
        "cycle_roots_file",
        "provenance_spec",
        "provenance_spec_sha256",
        "predecessor_ledger_spec",
        "predecessor_ledger_spec_sha256",
        "release_inputs_root",
        "release_inputs_manifest_sha256",
        "baseline_roots",
        "baseline_declared_inputs_path",
        "baseline_cost_root_id",
        "calendar_attempt_run",
        "calendar_attempt_spec",
        "calendar_seed_authority",
        "calendar_seed_authority_sha256",
        "predecessor_selected_inputs",
        "predecessor_selected_inputs_sha256",
        "predecessor_prep_spec",
        "predecessor_prep_spec_sha256",
        "selected_files",
        "factors_bundle",
        "sector_bundle",
        "style_bundle",
        "factors_bundle_id",
        "sector_bundle_id",
        "style_bundle_id",
        "weekly_gap_fill_spec",
        "vendor_gap_fills",
        "model_vs_actual_input",
        "account_financing",
        "statement_reserves",
        "account_roles",
        "quantbase_fill_closes",
        "zero_financing_observations",
        "schwab_gross_exposure",
        "schwab_margin_interest",
        "event_completeness_declaration",
        "quantbase_position_closes",
        "quantbase_rollback",
        "quantbase_retired_capture",
        "implementation_model_book_perf",
        "prep_pins",
        "prep_pin_root_key",
        "prep_pin_root",
        "prep_dirs",
        "prep_omit",
    }
    for tool in re.findall(r"\{(?:tools|mvp2)\}/([\w.]+)", json.dumps(graph)):
        base = (
            "tools"
            if (REPO_ROOT / "tools" / tool).exists()
            else "ops/mvp2-release/scripts"
        )
        assert (REPO_ROOT / base / tool).is_file(), tool


def test_a_changed_run_configuration_invalidates_completed_stages(
    world: dict[str, Any],
) -> None:
    graph = _graph(world, CHAIN)
    assert _drive(world, graph) == 0
    _config(world, requested_as_of="2026-09-18")
    assert _drive(world, graph) == 2
    assert _drive(world, graph, "--only", "one", "--replace") == 0


def test_kept_stages_are_revalidated_before_success_is_reported(
    world: dict[str, Any],
) -> None:
    graph = _graph(world, CHAIN)
    assert _drive(world, graph) == 0
    (world["cycle"] / "two.txt").write_text("edited", encoding="utf-8")
    assert _drive(world, graph) == 2
    (world["cycle"] / "two.txt").write_text("2", encoding="utf-8")
    assert _drive(world, graph) == 0
    (world["cycle"] / "one.txt").unlink()
    assert _drive(world, graph) == 2
    (world["cycle"] / "one.txt").write_text("1", encoding="utf-8")
    (world["repo"] / "tracked.txt").write_text("dirty\n", encoding="utf-8")
    assert _drive(world, graph) == 2


def test_directory_digest_sees_same_length_edits(tmp_path: Path) -> None:
    (tmp_path / "f.json").write_text("aaaa", encoding="utf-8")
    before = driver.path_digest(tmp_path)
    (tmp_path / "f.json").write_text("bbbb", encoding="utf-8")
    assert driver.path_digest(tmp_path) != before


def test_a_stage_that_omits_a_declared_output_fails(world: dict[str, Any]) -> None:
    stage = {
        "id": "partial",
        "outputs": ["{cycle}/a.txt", "{cycle}/b.txt"],
        "argv": _write_stage("{cycle}/a.txt"),
    }
    assert _drive(world, _graph(world, [stage])) == 1
    state = json.loads((world["cycle"] / driver.STATE_NAME).read_text(encoding="utf-8"))
    assert "b.txt" in state["stages"]["partial"]["failures"][0]


def _guard_world(world: dict[str, Any], *, spec_under_live: bool) -> Path:
    live = world["tmp"] / "live"
    scratch = world["tmp"] / "scratch"
    base = live if spec_under_live else scratch
    (base / "dataPortfolio").mkdir(parents=True)
    spec = world["tmp"] / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "coordination_root": str(base / "dataPortfolio" / "releases"),
                "roots": {"r": str(base / "dataPortfolio" / "r")},
                "companions": [],
                "state_root": str(scratch),
            }
        ),
        encoding="utf-8",
    )
    _config(world, mode="probe", live_workspace=str(live))
    return spec


GUARDED = {
    "id": "guarded",
    "guard_spec": "{spec_path}",
    "outputs": ["{cycle}/g.txt"],
    "argv": _write_stage("{cycle}/g.txt"),
}


def test_probe_refuses_a_spec_bound_to_the_live_workspace(
    world: dict[str, Any],
) -> None:
    spec = _guard_world(world, spec_under_live=True)
    _config(world, spec_path=str(spec))
    assert _drive(world, _graph(world, [GUARDED])) == 2
    assert not (world["cycle"] / "g.txt").exists()


def test_probe_accepts_a_scratch_spec_and_release_mode_does_not_guard(
    world: dict[str, Any],
) -> None:
    spec = _guard_world(world, spec_under_live=False)
    _config(world, spec_path=str(spec))
    assert _drive(world, _graph(world, [GUARDED])) == 0
    live_spec = _guard_world(world, spec_under_live=True)
    _config(world, spec_path=str(live_spec), mode="release")
    assert (
        _drive(world, _graph(world, [GUARDED]), "--only", "guarded", "--replace") == 0
    )


def test_probe_refuses_a_live_portfolio_root_argument(world: dict[str, Any]) -> None:
    _guard_world(world, spec_under_live=False)
    _config(world, portfolio_root=str(world["tmp"] / "live" / "dataPortfolio"))
    stage = {
        "id": "g",
        "live_guard_keys": ["portfolio_root"],
        "outputs": ["{cycle}/g.txt"],
        "argv": _write_stage("{cycle}/g.txt"),
    }
    assert _drive(world, _graph(world, [stage])) == 2


def test_mode_must_be_declared(world: dict[str, Any]) -> None:
    config = json.loads(world["config"].read_text(encoding="utf-8"))
    del config["mode"]
    world["config"].write_text(json.dumps(config), encoding="utf-8")
    assert _drive(world, _graph(world, CHAIN)) == 2


def test_probe_refuses_a_live_retained_cache_even_when_the_portfolio_root_is_scratch(
    world: dict[str, Any],
) -> None:
    _guard_world(world, spec_under_live=False)
    _config(
        world,
        portfolio_root=str(world["tmp"] / "scratch" / "dataPortfolio"),
        retained_cache_root=str(world["tmp"] / "live" / "cache"),
    )
    stage = {
        "id": "g",
        "live_guard_keys": ["portfolio_root", "retained_cache_root"],
        "outputs": ["{cycle}/g.txt"],
        "argv": _write_stage("{cycle}/g.txt"),
    }
    assert _drive(world, _graph(world, [stage])) == 2


def test_stage_records_from_release_mode_are_not_reused_by_a_probe(
    world: dict[str, Any],
) -> None:
    graph = _graph(world, CHAIN)
    assert _drive(world, graph) == 0
    _config(world, mode="probe", live_workspace=str(world["tmp"] / "live"))
    assert _drive(world, graph) == 2


def test_the_shipped_graph_guards_every_stage_that_binds_a_root_or_cache() -> None:
    graph = json.loads(
        (REPO_ROOT / "ops" / "mvp2-release" / "release-stages.json").read_text(
            encoding="utf-8"
        )
    )
    by_id = {stage["id"]: stage for stage in graph["stages"]}
    assert set(by_id["production-spec"]["live_guard_keys"]) == {
        "portfolio_root",
        "retained_cache_root",
    }
    assert set(by_id["pipeline-spec"]["live_guard_keys"]) == {
        "build_portfolio_root",
        "retained_cache_root",
    }


def _node(node_id: str, generation: str) -> dict[str, Any]:
    return {
        "kind": "GENERATION",
        "node_id": node_id,
        "depends_on": [],
        "root_id": "r",
        "generation_id": generation,
        "manifest_sha256": "m" * 64,
        "release_target": True,
    }


def _spec(path: Path, base: Path, commit: str, generation: str = "G1") -> None:
    (base / "coord" / "releases").mkdir(parents=True, exist_ok=True)
    (base / "root").mkdir(exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "coordination_root": str(base / "coord"),
                "roots": {"r": str(base / "root")},
                "companions": [],
                "code_commit": commit,
                "as_of_date": "2026-09-17",
                "pipeline_id": "p",
                "nodes": [_node("n1", generation)],
            }
        ),
        encoding="utf-8",
    )


GATE_STAGE = {
    "id": "commit",
    "commit_gate": {
        "spec": "{cycle}/spec.json",
        "replica_spec": "{cycle}/replica-spec.json",
        "replica_stages": ["replica-commit", "replica-restore"],
        "inputs_same": [["{cycle}/pg.json", "{cycle}/replica-pg.json"]],
        "pointer_snapshot": "{cycle}/after.json",
    },
    "outputs": ["{cycle}/committed.txt"],
    "argv": _write_stage("{cycle}/committed.txt"),
}
GATE_DERIVE = {
    "release_id": {"json_field": ["{cycle}/execute-stage.json", "release_id"]}
}


def _gate_world(world: dict[str, Any]) -> dict[str, Any]:
    cycle, tmp = world["cycle"], world["tmp"]
    cycle.mkdir(parents=True, exist_ok=True)
    commit = json.loads(world["config"].read_text(encoding="utf-8"))["code_commit"]
    _spec(cycle / "spec.json", tmp / "real", commit)
    _spec(cycle / "replica-spec.json", tmp / "replica", commit)
    (tmp / "real" / "coord" / "releases" / "R1").mkdir()
    (cycle / "execute-stage.json").write_text('{"release_id": "R1"}', encoding="utf-8")
    for name in ("pg.json", "replica-pg.json"):
        (cycle / name).write_text("[]", encoding="utf-8")
    (cycle / "after.json").write_text(
        json.dumps(driver.pointer_snapshot(cycle / "spec.json")), encoding="utf-8"
    )
    record = {"status": "ok", "code_commit": commit, "outputs": {}}
    (cycle / driver.STATE_NAME).write_text(
        json.dumps({"stages": {"replica-commit": record, "replica-restore": record}}),
        encoding="utf-8",
    )
    return {"commit": commit, "graph": _graph(world, [GATE_STAGE], derive=GATE_DERIVE)}


def _commit(
    world: dict[str, Any], gate: dict[str, Any], confirm: str | None = "R1"
) -> int:
    args = ["--confirm-release-id", confirm] if confirm else []
    return _drive(world, gate["graph"], *args)


def test_commit_runs_for_the_confirmed_release_after_a_matching_replica(
    world: dict[str, Any],
) -> None:
    gate = _gate_world(world)
    assert _commit(world, gate) == 0
    assert (world["cycle"] / "committed.txt").is_file()


@pytest.mark.parametrize("confirm", [None, "R2"])
def test_commit_refuses_without_the_owner_confirmed_exact_release(
    world: dict[str, Any], confirm: str | None
) -> None:
    gate = _gate_world(world)
    assert _commit(world, gate, confirm) == 2
    assert not (world["cycle"] / "committed.txt").exists()


def test_commit_refuses_probe_mode(world: dict[str, Any]) -> None:
    gate = _gate_world(world)
    _config(world, mode="probe")
    assert _commit(world, gate) == 2


def test_commit_refuses_a_missing_or_foreign_replica_receipt(
    world: dict[str, Any],
) -> None:
    gate = _gate_world(world)
    state_path = world["cycle"] / driver.STATE_NAME
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["stages"]["replica-restore"]["status"] = "failed"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert _commit(world, gate) == 2
    state["stages"]["replica-restore"].update(status="ok", code_commit="0" * 40)
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert _commit(world, gate) == 2
    del state["stages"]["replica-restore"]
    state_path.write_text(json.dumps(state), encoding="utf-8")
    assert _commit(world, gate) == 2


def test_commit_refuses_a_replica_with_a_different_topology_or_inputs(
    world: dict[str, Any],
) -> None:
    gate = _gate_world(world)
    _spec(
        world["cycle"] / "replica-spec.json",
        world["tmp"] / "replica",
        gate["commit"],
        generation="G2",
    )
    assert _commit(world, gate) == 2
    _spec(
        world["cycle"] / "replica-spec.json", world["tmp"] / "replica", gate["commit"]
    )
    (world["cycle"] / "replica-pg.json").write_text(
        '[{"root_id": "x"}]', encoding="utf-8"
    )
    assert _commit(world, gate) == 2


def test_commit_refuses_an_unprepared_release_or_moved_pointers(
    world: dict[str, Any],
) -> None:
    gate = _gate_world(world)
    (world["tmp"] / "real" / "coord" / "releases" / "R1").rmdir()
    assert _commit(world, gate) == 2
    (world["tmp"] / "real" / "coord" / "releases" / "R1").mkdir()
    (world["tmp"] / "real" / "root" / "CURRENT.json").write_text(
        '{"generation_id": "G9"}', encoding="utf-8"
    )
    assert _commit(world, gate) == 2


def test_commit_refuses_a_spec_bound_to_another_code_commit(
    world: dict[str, Any],
) -> None:
    gate = _gate_world(world)
    for name, base in (("spec.json", "real"), ("replica-spec.json", "replica")):
        _spec(world["cycle"] / name, world["tmp"] / base, "f" * 40)
    assert _commit(world, gate) == 2


def test_commit_gate_without_driver_replica_checks_needs_only_receipt_and_confirmation(
    world: dict[str, Any],
) -> None:
    gate = _gate_world(world)
    stage = {
        "id": "commit",
        "commit_gate": {
            "spec": "{cycle}/spec.json",
            "replica_receipt": "{cycle}/replica-receipt.json",
            "pointer_snapshot": "{cycle}/after.json",
        },
        "outputs": ["{cycle}/committed.txt"],
        "argv": _write_stage("{cycle}/committed.txt"),
    }
    gate["graph"] = _graph(world, [stage], derive=GATE_DERIVE)
    assert _commit(world, gate) == 2
    (world["cycle"] / "replica-receipt.json").write_text("{}", encoding="utf-8")
    assert _commit(world, gate) == 0


def test_an_explicit_stage_is_not_part_of_everything(world: dict[str, Any]) -> None:
    stages = [dict(CHAIN[0]), {**CHAIN[1], "explicit": True}]
    graph = _graph(world, stages)
    assert _drive(world, graph) == 0
    assert (world["cycle"] / "one.txt").is_file() and not (
        world["cycle"] / "two.txt"
    ).exists()
    assert _drive(world, graph, "--through", "two") == 0
    assert (world["cycle"] / "two.txt").is_file()


def test_the_shipped_graph_ends_in_an_explicit_gated_commit_stage() -> None:
    graph = json.loads(
        (REPO_ROOT / "ops" / "mvp2-release" / "release-stages.json").read_text(
            encoding="utf-8"
        )
    )
    last = next(stage for stage in graph["stages"] if stage["id"] == "commit")
    assert last["explicit"] is True
    assert set(last["commit_gate"]) == {
        "spec",
        "replica_spec",
        "replica_verify",
        "replica_receipt",
        "pointer_snapshot",
    }
    assert "--replica-receipt" in last["argv"] and "--commit" in last["argv"]


def test_topology_ignores_companion_source_paths(tmp_path: Path) -> None:
    def spec(source: str) -> Path:
        path = tmp_path / f"{Path(source).name}.json"
        path.write_text(
            json.dumps(
                {
                    "nodes": [],
                    "code_commit": "c",
                    "as_of_date": "d",
                    "pipeline_id": "p",
                    "companions": [
                        {
                            "companion_id": "x",
                            "root_id": "r",
                            "relative_path": "a",
                            "sha256": "h",
                            "source_path": source,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return path

    assert driver.spec_topology(spec("C:/real/x")) == driver.spec_topology(
        spec("C:/replica/x")
    )


def test_the_final_pack_follows_the_commit_and_the_probe_pack_never_does() -> None:
    graph = json.loads(
        (REPO_ROOT / "ops" / "mvp2-release" / "release-stages.json").read_text(
            encoding="utf-8"
        )
    )
    ids = [stage["id"] for stage in graph["stages"]]
    by_id = {stage["id"]: stage for stage in graph["stages"]}
    assert ids.index("pack-evidence") > ids.index("commit")
    assert (
        by_id["pack-evidence"]["requires"]
        == ["post-commit-verify", "archive", "export", "release-record"]
        and by_id["post-commit-verify"]["requires"] == ["commit"]
        and ids.index("post-commit-verify") > ids.index("commit")
        and by_id["pack-evidence"]["only_mode"] == "release"
    )
    assert (
        ids.index("pack-probe") < ids.index("commit")
        and by_id["pack-probe"]["only_mode"] == "probe"
    )


def test_through_an_explicit_stage_includes_the_explicit_stages_before_it(
    world: dict[str, Any],
) -> None:
    stages = [{**CHAIN[0], "explicit": True}, {**CHAIN[1], "explicit": True}]
    graph = _graph(world, stages)
    assert _drive(world, graph) == 0
    assert not (world["cycle"] / "one.txt").exists()
    assert _drive(world, graph, "--through", "two") == 0
    assert (world["cycle"] / "one.txt").is_file() and (
        world["cycle"] / "two.txt"
    ).is_file()


def test_only_mode_stages_refuse_the_other_mode(world: dict[str, Any]) -> None:
    stage = {
        "id": "p",
        "only_mode": "probe",
        "outputs": ["{cycle}/p.txt"],
        "argv": _write_stage("{cycle}/p.txt"),
    }
    assert _drive(world, _graph(world, [stage])) == 2
    _config(world, mode="probe", live_workspace=str(world["tmp"] / "live"))
    assert _drive(world, _graph(world, [stage])) == 0


def test_stage_timing_env_sets_the_driver_log_when_unset_or_empty(
    tmp_path: Path,
) -> None:
    default = tmp_path / "cycle" / "stage-timing" / "s.1.jsonl"
    repo = tmp_path / "repo"
    for env in ({}, {"QE_STAGE_TIMING_LOG": ""}, {"QE_STAGE_TIMING_LOG": "  "}):
        assert driver.stage_timing_env(env, default, repo) == str(default)
        assert env["QE_STAGE_TIMING_LOG"] == str(default)


def test_stage_timing_env_keeps_an_absolute_log_outside_the_repo(
    tmp_path: Path,
) -> None:
    own = tmp_path / "elsewhere" / "mine.jsonl"
    env = {"QE_STAGE_TIMING_LOG": str(own)}
    assert driver.stage_timing_env(env, tmp_path / "d.jsonl", tmp_path / "repo") == str(
        own
    )
    assert env["QE_STAGE_TIMING_LOG"] == str(own)


def test_stage_timing_env_refuses_a_relative_or_in_repo_log(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    default = tmp_path / "d.jsonl"
    for bad, reason in (
        ("timing.jsonl", "absolute"),
        (str(Path("sub") / "t.jsonl"), "absolute"),
        (str(repo / "t.jsonl"), "outside the repository"),
        (str(repo / "a" / ".." / "t.jsonl"), "outside the repository"),
    ):
        env = {"QE_STAGE_TIMING_LOG": bad}
        with pytest.raises(driver.Refusal, match=reason):
            driver.stage_timing_env(env, default, repo)
        assert env["QE_STAGE_TIMING_LOG"] == bad  # nothing launched, nothing rewritten


def test_a_stage_gets_the_timing_log_even_when_the_operator_exports_it_empty(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QE_STAGE_TIMING_LOG", "")
    stage = {
        "id": "t",
        "outputs": ["{cycle}/t.txt"],
        "argv": [
            "{python}",
            "-c",
            "import os,sys;open(sys.argv[1],'w').write(os.environ['QE_STAGE_TIMING_LOG'])",
            "{cycle}/t.txt",
        ],
    }
    assert _drive(world, _graph(world, [stage])) == 0
    state = json.loads((world["cycle"] / driver.STATE_NAME).read_text("utf-8"))
    log = state["stages"]["t"]["timing_log"]
    assert Path(log).parent == world["cycle"] / "stage-timing"
    assert (world["cycle"] / "t.txt").read_text("utf-8") == log


def test_a_relative_operator_timing_log_fails_the_stage_before_it_launches(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QE_STAGE_TIMING_LOG", "timing.jsonl")
    stage = {
        "id": "t",
        "outputs": ["{cycle}/t.txt"],
        "argv": _write_stage("{cycle}/t.txt"),
    }
    assert _drive(world, _graph(world, [stage])) != 0
    assert not (world["cycle"] / "t.txt").exists()
    # refused before any stage state: no "running" record that reconcile would turn into "interrupted"
    state_file = world["cycle"] / driver.STATE_NAME
    if state_file.exists():
        assert "t" not in json.loads(state_file.read_text("utf-8"))["stages"]
    assert not list(world["cycle"].glob("*.prev-*"))


def test_a_rehearsal_refuses_publication_and_live_write_targets(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    graph = _graph(world, [{"id": "commit", "argv": ["{python}", "-c", "pass"]}])
    _config(world, rehearsal_root=str(world["tmp"]))
    assert _drive(world, graph) == 2
    assert "rehearsal: stop before publication" in capsys.readouterr().err
    _config(
        world,
        rehearsal_root=str(world["tmp"]),
        coordination_root=str(world["tmp"].parent / "live"),
    )
    assert _drive(world, graph, "--through", "commit") == 2
    assert "coordination_root" in capsys.readouterr().err


def test_the_cycle_runs_each_gate_where_its_inputs_exist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import release_preflight

    calls: list[str] = []

    (tmp_path / "ledger/generations/abc").mkdir(parents=True)
    (tmp_path / "c.json").write_text("{}", encoding="utf-8")

    import release_second_pass

    class Stub:
        cycle = tmp_path
        values = {"coordination_root": "c"}

        def stage(self, name: str) -> dict[str, list[str]]:
            return {"needs_gate": ["g0", "g1"]} if name == "attended" else {}

    monkeypatch.setattr(driver, "load_run", lambda *a: Stub())
    monkeypatch.setattr(driver, "_select", lambda *a: ["ledger", "attended"])
    monkeypatch.setattr(driver, "main", lambda argv: calls.append(argv[-1]) or 0)
    monkeypatch.setattr(
        release_preflight, "main", lambda argv: calls.append(argv[0]) or 0
    )
    monkeypatch.setattr(release_second_pass, "second_pass", lambda *a: True)
    monkeypatch.setattr(
        driver, "rerun_prep_spec", lambda *a: calls.append("rerun") or 0
    )
    monkeypatch.setattr(release_second_pass, "place", lambda *a: calls.append("place"))
    assert driver.drive(tmp_path / "c.json", "dry-run", None) == 0
    assert calls == [
        "ledger",
        "--confirm-same-config",
        "g0",
        "prep-spec",
        "rerun",
        "g0",
        "place",
        "g1",
        "dry-run",
    ]
    pinned = json.loads((tmp_path / "c.json").read_text(encoding="utf-8"))
    assert pinned["ledger_generation"].endswith("ledger/generations/abc")
