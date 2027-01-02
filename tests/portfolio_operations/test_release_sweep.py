"""The sweeper removes a finished run's working files and nothing a later cycle or audit needs."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest


REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

import release_driver as driver  # noqa: E402
import release_sweep as sweep  # noqa: E402
from quant_engine.core import link_or_copy  # noqa: E402

LATER = 2 * sweep.IDLE_SECONDS


def _put(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _run(root: Path, name: str, **marker: Any) -> Path:
    run = root / name
    _put(run / ".run.json", json.dumps({"class": "experiment", **marker}))
    return run


def _cycle(run: Path, **stages: str) -> Path:
    """A driver cycle whose named stages finished with the given status."""

    cycle = run / "world" / "p1"
    rows = {
        name.replace("_", "-"): {
            "status": status,
            "finished_at": "2026-12-01T00:00:00+00:00",
        }
        for name, status in stages.items()
    }
    _put(cycle / "release-driver-state.json", json.dumps({"stages": rows}))
    return cycle


def _archive(data: Path, sources: dict[str, Path], withheld: list[str] = []) -> None:
    """The latest release archive, as far as the sweeper reads it."""

    root = data / "evidence" / "release-archives"
    manifest = {
        "schema": "qe-release-archive/1",
        "created_at": "2026-12-02T00:00:00+00:00",
        "cutoff": "2026-12-24",
        "sources": {label: str(path) for label, path in sources.items()},
        "inputs": [{"path": p, "withheld": "login data"} for p in withheld],
    }
    path = _put(root / "a1" / "manifest.json", json.dumps(manifest))
    _put(
        root / "LATEST.json",
        json.dumps(
            {
                "schema": "qe-release-archive-latest/1",
                "archive": "a1",
                "manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        ),
    )


def _link_dir(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def _published_run(tmp: Path) -> tuple[Path, Path, dict[str, str]]:
    data = tmp / "data"
    run = _run(tmp / "qe", "now")
    cycle = _cycle(run, pack_evidence="ok")
    _put(run / "world" / "run-p1.json")
    _put(cycle / "logs" / "one.1.log")
    _put(cycle / "production" / "production-spec.json")
    _put(cycle / "cache" / "fit.json", "y" * 5000)
    _put(run / "world" / "dataIBKR" / "statement.xml", "y" * 5000)
    _put(run / "ev" / "capture.csv")
    _put(run / "scratch.py")
    _put(run / "world" / "hars" / "login.har", "cookie")
    _archive(data, {"world": run / "world"}, ["world/hars/login.har"])
    return run, cycle, {"ceremony": "full", "source_workspace": str(data)}


def test_a_published_run_keeps_only_records_and_what_the_archive_withheld(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run, cycle, values = _published_run(tmp_path)
    outside = _put(tmp_path / "outside" / "precious.txt")
    _link_dir(run / "world" / "ws", outside.parent)
    sealed = cycle / "cache" / "fit.json"
    os.chmod(sealed, 0o444)

    sweep.sweep_stage(values, cycle)

    left = sorted(p.relative_to(run).as_posix() for p in run.rglob("*") if p.is_file())
    assert left == [
        ".run.json",
        "world/hars/login.har",
        "world/p1/logs/one.1.log",
        "world/p1/production/production-spec.json",
        "world/p1/release-driver-state.json",
        "world/run-p1.json",
    ]
    assert (
        outside.read_text(encoding="utf-8") == "x"
    )  # the junction went, not its target
    assert not os.path.lexists(run / "world" / "ws")
    assert "freed " in capsys.readouterr().out


@pytest.mark.parametrize("marker", [{"keep": True}, {"class": "evidence"}])
def test_a_kept_or_evidence_run_is_never_touched(
    tmp_path: Path, marker: dict[str, Any]
) -> None:
    run, cycle, values = _published_run(tmp_path)
    _put(run / ".run.json", json.dumps(marker))
    sweep.sweep_stage(values, cycle)
    assert (cycle / "cache" / "fit.json").exists()


def test_the_project_folder_is_never_taken_for_a_run(tmp_path: Path) -> None:
    run, cycle, values = _published_run(tmp_path)
    (run / ".run.json").unlink()  # the run lost its marker
    for marker in ({"owner": "legacy"}, {"owner": "pid1"}):
        _put(run.parent / ".run.json", json.dumps(marker))
        _run(run.parent, "sibling")
        sweep.sweep_stage(values, cycle)
        sweep.sweep_others(
            values, cycle, [], processes=lambda: [], now=time.time() + LATER
        )
        assert (run / "scratch.py").exists()


def test_nothing_is_removed_without_an_archive_or_a_rehearsal_root(
    tmp_path: Path,
) -> None:
    run, cycle, values = _published_run(tmp_path)
    sweep.sweep_stage({**values, "source_workspace": str(tmp_path / "none")}, cycle)
    sweep.sweep_stage({**values, "ceremony": "replica-only"}, cycle)
    assert (run / "scratch.py").exists()


def test_a_rehearsal_keeps_its_captures(tmp_path: Path) -> None:
    run, cycle, values = _published_run(tmp_path)
    sweep.sweep_stage(
        {**values, "ceremony": "replica-only", "rehearsal_root": str(run)}, cycle
    )
    assert (run / "ev" / "capture.csv").exists() and not (run / "scratch.py").exists()


def _repo(path: Path, origin: Path) -> None:
    def git(*args: str, cwd: Path = path) -> None:
        subprocess.run(
            ["git", "-c", "user.email=t@example.test", "-c", "user.name=t", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
        )

    if not origin.exists():
        origin.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=origin)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=origin)
    git("clone", "-q", str(origin), str(path), cwd=origin)


def test_other_runs_are_swept_only_when_finished_and_safe(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    runs, data = tmp_path / "qe", tmp_path / "data"
    current = _run(runs, "current")
    predecessor = _run(runs, "predecessor")
    _cycle(predecessor, commit="ok")
    _put(predecessor / "world" / "p1" / "release-archive.json")
    _put(predecessor / "world" / "big.bin")
    _archive(data, {"world": predecessor / "world"})
    made: dict[str, Path] = {}
    for name, stages in {
        "failed": {"attended": "failed"},
        "stale_dry_run": {"dry_run": "ok"},
        "waiting": {"dry_run": "ok"},
        "dirty": {"attended": "failed"},
        "merged": {"attended": "failed"},
        "in_use": {"attended": "failed"},
        "named": {"attended": "failed"},
        "captured": {"attended": "failed"},
    }.items():
        made[name] = _run(runs, name)
        _cycle(made[name], **stages)
        _put(made[name] / "world" / "big.bin", "y" * 100)
    state = made["waiting"] / "world" / "p1" / "release-driver-state.json"
    state.write_text(
        json.dumps(
            {
                "stages": {
                    "dry-run": {
                        "status": "ok",
                        "finished_at": "2026-12-03T00:00:00+00:00",
                    }
                }
            }
        )
    )
    _put(made["captured"] / "ev" / "only-copy.csv")
    origin = tmp_path / "origin"
    _repo(made["dirty"] / "src", origin)
    _put(made["dirty"] / "src" / "new.py")
    _repo(made["merged"] / "src", origin)
    unrelated = _run(runs, "unrelated")
    _put(unrelated / "notes.txt")

    sweep.sweep_others(
        {"source_workspace": str(data)},
        current / "world" / "p1",
        [str(made["named"] / "world" / "x.json")],
        processes=lambda: [f"python tool.py --out {made['in_use']}\\o"],
        now=time.time() + LATER,
    )

    gone = {name for name, run in made.items() if not run.exists()}
    assert gone == {"failed", "stale_dry_run", "merged"}
    assert (predecessor / "world" / "big.bin").exists()  # the next cycle's inputs
    assert (unrelated / "notes.txt").exists()
    # an unpublished cutoff's captures stay, the rest of the run goes
    assert (made["captured"] / "ev" / "only-copy.csv").exists()
    assert not (made["captured"] / "world" / "big.bin").exists()
    said = capsys.readouterr().out
    assert "waiting to publish" in said and "uncommitted changes" in said


def test_a_run_written_today_or_by_a_rehearsal_is_left(tmp_path: Path) -> None:
    current, other = _run(tmp_path / "qe", "current"), _run(tmp_path / "qe", "other")
    _cycle(other, attended="failed")
    cycle = current / "world" / "p1"
    sweep.sweep_others({}, cycle, [], processes=lambda: [])
    sweep.sweep_others({}, cycle, [], processes=lambda: None, now=time.time() + LATER)
    sweep.sweep_others(
        {"rehearsal_root": str(current)},
        cycle,
        [],
        processes=lambda: [],
        now=time.time() + LATER,
    )
    assert other.exists()


def test_superseded_cache_store_copies_go(tmp_path: Path) -> None:
    current, data = _run(tmp_path / "qe", "current"), tmp_path / "data"
    _archive(data, {})
    old = _run(tmp_path / "qe" / "cache-store", "0" * 16)
    _put(old / "cachebase" / "fit.json")
    sweep.sweep_others(
        {"source_workspace": str(data)},
        current / "world" / "p1",
        [],
        processes=lambda: [],
    )
    assert not old.exists()


def test_a_link_only_inside_one_run_and_never_for_a_generation(tmp_path: Path) -> None:
    run = _run(tmp_path, "run")
    source = _put(run / "in" / "a.xml")
    (run / "ri").mkdir()
    link_or_copy(source, run / "ri" / "a.xml")
    assert os.stat(source).st_nlink == 2
    # replacing a linked target never writes through it
    link_or_copy(_put(run / "in" / "b.xml", "b"), run / "ri" / "a.xml")
    assert source.read_text(encoding="utf-8") == "x"
    for target in (
        tmp_path / "outside.xml",
        _put(run / "generations" / "g" / "k").parent / "a",
    ):
        link_or_copy(source, target)
        assert os.stat(target).st_nlink == 1
    assert os.stat(source).st_nlink == 1


def test_the_sweep_ends_a_run_and_a_second_invocation_still_passes(
    tmp_path: Path,
) -> None:
    from test_release_driver import _drive, _graph, _write_stage, world as fixture

    made = fixture.__wrapped__(tmp_path)
    graph = _graph(
        made,
        [
            {
                "id": "ceremony",
                "outputs": ["{cycle}/one.txt"],
                "argv": _write_stage("{cycle}/one.txt"),
            },
            {
                "id": "sweep",
                "explicit": True,
                "requires": ["ceremony"],
                "builtin": "sweep",
            },
        ],
    )
    config = json.loads(made["config"].read_text())
    root = _run(tmp_path, "rehearsal")
    _put(root / "working.bin")
    made["config"].write_text(
        json.dumps({**config, "ceremony": "replica-only", "rehearsal_root": str(root)})
    )
    import release_rehearsal

    enforce, seed = release_rehearsal.enforce, release_rehearsal.seed_mirror
    check = release_rehearsal.check_config
    try:
        release_rehearsal.check_config = lambda _config: None
        release_rehearsal.enforce = lambda _root: None
        release_rehearsal.seed_mirror = lambda *_a: None
        made["config"].write_text(
            json.dumps(
                {
                    **json.loads(made["config"].read_text()),
                    "source_workspace": str(tmp_path / "data"),
                }
            )
        )
        assert _drive(made, graph, "--through", "ceremony") == 0
        assert not (root / "working.bin").exists()
        _put(made["cycle"] / "one.txt", "changed")
        assert _drive(made, graph, "--through", "ceremony") == 0
    finally:
        release_rehearsal.enforce, release_rehearsal.seed_mirror = enforce, seed
        release_rehearsal.check_config = check
    state = json.loads((made["cycle"] / driver.STATE_NAME).read_text())
    assert state["stages"]["sweep"]["status"] == "ok"


def test_hars_any_run_names_survive_a_second_sweep(tmp_path: Path) -> None:
    run, cycle, values = _published_run(tmp_path)
    _put(run / "p123-hars" / "a.har", "cookie")
    _put(cycle / "p123-inputs" / "har-root.txt", str(run / "p123-hars"))
    sweep.sweep_stage(values, cycle)
    sweep.sweep_stage(values, cycle)
    assert (run / "p123-hars" / "a.har").exists()

    # the note in a later, failed run protects the HARs of this one
    later = _run(run.parent, "later")
    _put(later / "world" / "p1" / "p123-inputs" / "har-root.txt", str(run / "old-hars"))
    _put(run / "old-hars" / "b.har", "cookie")
    sweep.sweep_stage(values, cycle)
    assert (run / "old-hars" / "b.har").exists()


@pytest.mark.parametrize("stage", ["dry-run", "attended"])
def test_a_newer_or_waiting_cycle_of_the_same_run_is_left(
    tmp_path: Path, stage: str
) -> None:
    run, cycle, values = _published_run(tmp_path)
    _put(cycle / "release-archive.json")
    _put(
        cycle / "release-driver-state.json",
        json.dumps({"stages": {"commit": {"status": "ok"}}}),
    )
    pending = run / "world" / "p2"
    row = {"status": "ok", "finished_at": "2026-12-03T00:00:00+00:00"}
    _put(pending / "release-driver-state.json", json.dumps({"stages": {stage: row}}))
    _put(pending / "in" / "declaration.bin")
    _put(run / "ev" / "p2.csv")

    sweep.sweep_stage(values, cycle)
    assert (pending / "in" / "declaration.bin").exists()
    assert (run / "ev" / "p2.csv").exists()
    assert not (run / "scratch.py").exists()

    # as another run, a day has not passed since p2 was written
    sweep.sweep_others(
        values,
        _run(run.parent, "next") / "world" / "p1",
        [],
        processes=lambda: [],
    )
    assert (pending / "in" / "declaration.bin").exists()
