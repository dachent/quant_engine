from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

import pytest

from quant_engine.core import replica_gate

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "release_replica_tool", ROOT / "tools" / "release_replica.py"
)
assert _SPEC is not None and _SPEC.loader is not None
rr = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rr)

RID = "b" * 64
GEN = {"root-a": "a" * 64}


def _spec(base: Path) -> Any:
    spec = SimpleNamespace(
        code_commit="c" * 40,
        nodes=(SimpleNamespace(node_id="n1", declared_writes=(base / "out",)),),
        release_generations=GEN,
        coordination_root=base / "coord",
        state_root=base / "state",
        roots={"root-a": base / "root-a"},
        spec_sha256="d" * 64,
    )
    spec.to_dict = lambda: {
        "code_commit": "c" * 40,
        "arg": f"{base.as_posix()}/x",
        "nodes": ["n1"],
    }
    return spec


def _mark(base: Path, workspace: Path) -> None:
    base.mkdir(parents=True, exist_ok=True)
    (base / replica_gate.REPLICA_MARKER_NAME).write_text(
        json.dumps(
            {
                "kind": replica_gate.REPLICA_MARKER_KIND,
                "schema_version": 1,
                "source_workspace": workspace.as_posix(),
            }
        ),
        encoding="utf-8",
    )


class FakeRunner:
    def __init__(self, fail: str | None = None) -> None:
        self.fail = fail
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], stdout: Path, stderr: Path) -> int:
        args = [str(a) for a in argv]
        self.calls.append(args)
        tool = Path(args[1]).name
        stderr.write_bytes(b"")
        body = b""
        if tool == "data_pipeline.py" and "execute" in args:
            state = "COMMITTED" if "--commit" in args else "PREPARED"
            body = json.dumps(
                {"release_id": RID, "release_state": state, "spec_sha256": "d" * 64}
            ).encode()
        if "--evidence-dir" in args and "release-preflight" in args:
            evidence = Path(args[args.index("--evidence-dir") + 1])
            evidence.mkdir(parents=True, exist_ok=True)
            (evidence / "preflight.json").write_text("{}", encoding="utf-8")
        stdout.write_bytes(body)
        return 1 if self.fail and tool.startswith(self.fail) else 0


def _args(tmp: Path) -> argparse.Namespace:
    return argparse.Namespace(
        real_spec=tmp / "real.json",
        replica_spec=tmp / "replica.json",
        out_dir=tmp / "out",
        replica_panel_dir=tmp / "rp",
        real_panel_dir=tmp / "xp",
        expected=tmp / "e.json",
        cutoff="2026-09-17",
        crosswalk=tmp / "c.json",
        harness_code_commit="c" * 40,
        rehearsal_root=tmp / "reh",
        clean_room=tmp / "cr",
    )


@pytest.fixture
def specs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Any, Any]:
    real, replica = _spec(tmp_path / "real"), _spec(tmp_path / "replica")
    _mark(tmp_path / "replica", tmp_path / "real")
    monkeypatch.setattr(
        rr,
        "load_pipeline_spec",
        lambda p: replica if "replica" in Path(p).name else real,
    )
    monkeypatch.setattr(
        rr,
        "snapshot_pointers",
        lambda spec, out: out.write_text("{}", encoding="utf-8"),
    )
    return real, replica


def test_ceremony_runs_every_step_in_order_and_issues_a_valid_receipt(
    tmp_path: Path, specs: Any
) -> None:
    runner = FakeRunner()
    assert rr.replica_ceremony(_args(tmp_path), runner) == 0
    tools = [Path(c[1]).name for c in runner.calls]
    assert tools[:7] == [
        "portfolio_qc.py",
        "data_pipeline.py",
        "validate_generation.py",
        "validate_release_targets.py",
        "data_pipeline.py",
        "validate_generation.py",
        "post_commit_validation.py",
    ]
    # the three after-commit checks run side by side, so their start order is not fixed
    assert sorted(tools[7:]) == [
        "data_recovery_rehearsal.py",
        "portfolio_qc.py",
        "verify_release_restore.py",
    ]
    assert "--commit" in runner.calls[4]
    receipt = tmp_path / "out" / "replica-receipt.json"
    assert (
        replica_gate.verify_receipt(receipt, specs[0])["commit_result"]["release_state"]
        == "COMMITTED"
    )


BASIS = {
    "strategy_basis": "--strategy-basis",
    "sleeve_facts": "--sleeve-facts",
    "provider_ledger": "--provider-ledger",
    "ibkr_root": "--ibkr-root",
    "tag_map": "--tag-map",
}


def _validator_call(runner: FakeRunner) -> list[str]:
    return next(c for c in runner.calls if Path(c[1]).name == "validate_generation.py")


def test_ceremony_findings_carry_the_basis_inputs_the_attended_run_used(
    tmp_path: Path, specs: Any
) -> None:
    args = _args(tmp_path)
    for attr in BASIS:
        setattr(args, attr, tmp_path / f"{attr}.json")
    runner = FakeRunner()
    assert rr.replica_ceremony(args, runner) == 0
    call = _validator_call(runner)
    for attr, flag in BASIS.items():
        assert call[call.index(flag) + 1] == str(tmp_path / f"{attr}.json")


def test_ceremony_findings_without_basis_inputs_add_no_flags(
    tmp_path: Path, specs: Any
) -> None:
    runner = FakeRunner()
    assert rr.replica_ceremony(_args(tmp_path), runner) == 0
    assert not set(BASIS.values()) & set(_validator_call(runner))


def test_the_parser_takes_the_basis_inputs_on_ceremony_and_lanes() -> None:
    for name in ("ceremony", "lanes"):
        argv = [
            name, "--real-spec", "r", "--replica-spec", "p", "--out-dir", "o",
            "--replica-panel-dir", "d", "--cutoff", "2026-09-17",
            "--crosswalk", "c", "--harness-code-commit", "h", "--rehearsal-root", "x",
            "--clean-room", "z",
            *[v for a, f in BASIS.items() for v in (f, f"{a}.json")],
        ]  # fmt: skip
        if name == "lanes":
            argv += ["--real-panel-dir", "q"]
        parsed = rr._parser().parse_args(argv)
        for attr, flag in BASIS.items():
            assert getattr(parsed, attr) == Path(f"{attr}.json")


@pytest.mark.parametrize(
    "failing",
    [
        "portfolio_qc.py",
        "validate_release_targets.py",
        "post_commit_validation.py",
        "data_recovery_rehearsal.py",
        "verify_release_restore.py",
    ],
)
def test_failed_step_gives_a_receipt_the_gate_refuses(
    tmp_path: Path, specs: Any, failing: str
) -> None:
    assert rr.replica_ceremony(_args(tmp_path), FakeRunner(fail=failing)) == 1
    with pytest.raises(replica_gate.ReplicaGateError):
        replica_gate.verify_receipt(tmp_path / "out" / "replica-receipt.json", specs[0])


def test_ceremony_refuses_a_spec_outside_a_replica_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        rr, "load_pipeline_spec", lambda p: _spec(tmp_path / "unmarked")
    )
    with pytest.raises(rr.ReplicaToolError, match="copy"):
        rr.replica_ceremony(_args(tmp_path), FakeRunner())


def test_lanes_print_hash_then_commit_ready_only_when_both_pass(
    tmp_path: Path, specs: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    assert rr.lanes(_args(tmp_path), FakeRunner()) == 0
    out = capsys.readouterr().out
    assert f"HASH {RID}" in out
    assert out.strip().splitlines()[-1] == "COMMIT-READY"


def test_lanes_show_the_hash_but_not_commit_ready_when_replica_fails(
    tmp_path: Path, specs: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    runner = FakeRunner(fail="verify_release_restore.py")
    assert rr.lanes(_args(tmp_path), runner) == 1
    out = capsys.readouterr().out
    assert f"HASH {RID}" in out
    assert out.strip().splitlines()[-1].startswith("NOT COMMIT-READY")


def test_real_lane_never_commits(tmp_path: Path, specs: Any) -> None:
    runner = FakeRunner()
    assert rr.real_lane(_args(tmp_path), runner) == 0
    assert all("--commit" not in c for c in runner.calls)


def test_lanes_refuse_an_incomplete_replica_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        rr, "load_pipeline_spec", lambda p: _spec(tmp_path / "nomarker")
    )
    with pytest.raises(rr.ReplicaToolError, match="incomplete"):
        rr.lanes(_args(tmp_path), FakeRunner())


def test_copy_writes_marker_last_and_refuses_nonempty_target(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "dataPortfolio" / "generations" / "g1").mkdir(parents=True)
    (ws / "dataPortfolio" / "generations" / "g1" / "f.txt").write_text(
        "x", encoding="utf-8"
    )
    (ws / "dataPortfolio" / "CURRENT.json").write_text(
        json.dumps({"generation_id": "g1"}), encoding="utf-8"
    )
    (ws / "coord").mkdir()
    (ws / "coord" / "coordination-note.json").write_text("{}", encoding="utf-8")
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "roots": {"panel": str(ws / "dataPortfolio")},
                "coordination_root": str(ws / "coord"),
                "companions": [],
            }
        ),
        encoding="utf-8",
    )
    target = tmp_path / "replica"
    marker = rr.copy_replica(spec, ws, target)
    assert marker["kind"] == replica_gate.REPLICA_MARKER_KIND
    assert (
        target / "dataPortfolio" / "generations" / "g1" / "f.txt"
    ).read_text() == "x"
    assert (target / "coord" / "coordination-note.json").is_file()
    with pytest.raises(rr.ReplicaToolError, match="not empty"):
        rr.copy_replica(spec, ws, target)
    with pytest.raises(rr.ReplicaToolError, match="disjoint"):
        rr.copy_replica(spec, ws, ws / "inside")


def test_ceremony_flag_exists_only_while_it_runs(tmp_path: Path, specs: Any) -> None:
    flag = tmp_path / "out" / "ceremony.running"
    seen: list[bool] = []

    class Spy(FakeRunner):
        def __call__(self, argv: Sequence[str], stdout: Path, stderr: Path) -> int:
            seen.append(flag.exists())
            return super().__call__(argv, stdout, stderr)

    rr.replica_ceremony(_args(tmp_path), Spy())
    assert seen and all(seen) and not flag.exists()


def _committed_release(tmp: Path) -> tuple[Path, Path, Path]:
    """A real committed release (one root, one companion launcher); returns the workspace,
    the real root and the coordination root. Built with the release layer's own helpers."""

    helpers_spec = importlib.util.spec_from_file_location(
        "release_test_helpers", ROOT / "tests" / "core" / "test_release.py"
    )
    assert helpers_spec is not None and helpers_spec.loader is not None
    helpers = importlib.util.module_from_spec(helpers_spec)
    helpers_spec.loader.exec_module(helpers)
    ws = tmp / "ws"
    root = ws / "first"
    _, proposed = helpers._stage_pair(root, "first")
    (root / "index.html").write_bytes(b"old\n")
    coordination = ws / "coordination"
    content = b"R2 launcher\n"
    manifest = helpers.prepare_release(
        coordination_root=coordination,
        roots={"first": root},
        proposed_generations={"first": proposed.generation_id},
        code_commit=helpers.COMMIT,
        created_at=helpers.datetime(2026, 8, 2, 10, tzinfo=helpers.UTC),
        gates=helpers._gate(),
        companions=(
            helpers.CompanionInput("panel-launcher", "first", "index.html", content),
        ),
    )
    helpers.commit_release(
        coordination_root=coordination,
        release_id=manifest.release_id,
        roots={"first": root},
        companion_contents={"panel-launcher": content},
    )
    return ws, root, coordination


def _successor_spec(tmp: Path, ws: Path, root: Path, coordination: Path) -> Path:
    added = ws / "second"  # the successor adds a root the predecessor never bound
    added.mkdir()
    spec = tmp / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "roots": {"first": str(root), "second": str(added)},
                "coordination_root": str(coordination),
                "companions": [],
            }
        ),
        encoding="utf-8",
    )
    return spec


def test_copy_carries_the_committed_predecessor_companion_even_when_the_successor_adds_a_root(
    tmp_path: Path,
) -> None:
    ws, root, coordination = _committed_release(tmp_path)
    spec = _successor_spec(tmp_path, ws, root, coordination)
    replica = tmp_path / "replica"
    rr.copy_replica(spec, ws, replica)
    assert (replica / "first" / "index.html").read_bytes() == b"R2 launcher\n"
    assert (replica / "coordination" / "CURRENT_RELEASE.json").is_file()


def test_copy_refuses_a_real_companion_that_differs_from_the_committed_manifest(
    tmp_path: Path,
) -> None:
    ws, root, coordination = _committed_release(tmp_path)
    spec = _successor_spec(tmp_path, ws, root, coordination)
    (root / "index.html").write_bytes(b"tampered\n")
    with pytest.raises(rr.ReplicaToolError, match="differs from its manifest"):
        rr.copy_replica(spec, ws, tmp_path / "replica")


def test_copy_without_a_committed_release_has_no_companions_to_carry(
    tmp_path: Path,
) -> None:
    ws = tmp_path / "ws"
    (ws / "first").mkdir(parents=True)
    (ws / "coordination").mkdir()
    spec = tmp_path / "spec.json"
    spec.write_text(
        json.dumps(
            {
                "roots": {"first": str(ws / "first")},
                "coordination_root": str(ws / "coordination"),
                "companions": [],
            }
        ),
        encoding="utf-8",
    )
    rr.copy_replica(spec, ws, tmp_path / "replica")
    assert not (tmp_path / "replica" / "first" / "index.html").exists()


def test_real_lane_command_runs_lane_a_alone_with_the_basis_inputs() -> None:
    # the driver runs it beside `ceremony` in a parallel group: it needs no replica argument
    argv = [
        "real-lane", "--real-spec", "r", "--out-dir", "o", "--real-panel-dir", "q",
        "--cutoff", "2026-09-17", "--crosswalk", "c",
        *[v for a, f in BASIS.items() for v in (f, f"{a}.json")],
    ]  # fmt: skip
    parsed = rr._parser().parse_args(argv)
    assert parsed.command == "real-lane" and not hasattr(parsed, "replica_spec")
    for attr in BASIS:
        assert getattr(parsed, attr) == Path(f"{attr}.json")


def test_post_commit_validation_runs_after_the_commit_with_its_own_out(
    tmp_path: Path, specs: Any
) -> None:
    """#896: the validator is re-run after the commit; it never overwrites the findings
    the commit sink anchored on and it names the committed release pointer."""

    runner = FakeRunner()
    assert rr.replica_ceremony(_args(tmp_path), runner) == 0
    validators = [
        c for c in runner.calls if Path(c[1]).name == "validate_generation.py"
    ]
    assert len(validators) == 2
    pre, post = validators
    assert "--out" not in pre and "--release-pointer" not in pre
    assert post[post.index("--out") + 1].endswith("post-commit-findings.json")
    # kill test: the replica's coordination root, not the spec file's path
    assert post[post.index("--release-pointer") + 1] == str(
        specs[1].coordination_root / "CURRENT_RELEASE.json"
    )
    names = [Path(c[1]).name for c in runner.calls]
    assert names.index("post_commit_validation.py") > names.index(
        "validate_generation.py", 3
    )


def test_a_receipt_without_the_post_commit_validation_step_is_refused(
    tmp_path: Path, specs: Any
) -> None:
    assert rr.replica_ceremony(_args(tmp_path), FakeRunner()) == 0
    path = tmp_path / "out" / "replica-receipt.json"
    receipt = json.loads(path.read_bytes())
    receipt["steps"] = [
        s for s in receipt["steps"] if s["name"] != "post-commit-validation"
    ]
    path.write_bytes(json.dumps(receipt).encode())
    with pytest.raises(replica_gate.ReplicaGateError):
        replica_gate.verify_receipt(path, specs[0])


def test_a_copy_of_a_copy_keeps_the_original_identities(tmp_path: Path) -> None:
    original, mirror, replica = (tmp_path / n for n in ("ws", "mirror", "replica"))

    def spec(base: Path) -> dict[str, Any]:
        return {"coordination_root": str(base / "co"), "roots": {"a": str(base / "a")}}

    for base in (original, mirror, replica):
        (base / "a").mkdir(parents=True)
        (base / "co").mkdir()
    first = rr._identity_map(spec(original), original, mirror)
    (mirror / rr.REPLICA_MARKER_NAME).write_text(
        json.dumps({"identity_map": first}), encoding="utf-8"
    )
    found = rr._identity_map(spec(mirror), mirror, replica)
    assert {
        "source": rr.release_directory_identity(original / "a"),
        "copied": rr.release_directory_identity(replica / "a"),
    } in found
