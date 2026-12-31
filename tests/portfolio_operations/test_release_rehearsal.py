"""A rehearsal writes only under its own folder."""

import os
from pathlib import Path
import subprocess
import sys

import pytest

import release_rehearsal

CHILD = """
import os, sys
from pathlib import Path
inside, live = Path(sys.argv[1]), Path(sys.argv[2])
(inside / "new").mkdir()
(inside / "new" / "a.txt").write_text("ok")
live.joinpath("kept.txt").read_text()
live.mkdir(exist_ok=True)
for attempt in (
    lambda: (live / "stray.txt").write_text("x"),
    lambda: (live / "folder").mkdir(),
    lambda: os.replace(inside / "new" / "a.txt", live / "a.txt"),
    lambda: os.replace(live / "kept.txt", inside / "kept.txt"),
    lambda: (live / "kept.txt").unlink(),
    lambda: os.open(live / "low.txt", os.O_CREAT | os.O_WRONLY),
):
    try:
        attempt()
    except PermissionError:
        print("refused")
"""


def test_guard_refuses_writes_outside_the_root_in_a_child_python(
    tmp_path: Path,
) -> None:
    root, live = tmp_path / "run", tmp_path / "live"
    root.mkdir()
    live.mkdir()
    (live / "kept.txt").write_text("live")
    env = dict(os.environ)
    release_rehearsal.enforce(root, env)
    done = subprocess.run(
        [sys.executable, "-c", CHILD, str(root), str(live)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["refused"] * 6
    assert [p.name for p in live.iterdir()] == ["kept.txt"]


def test_every_write_setting_must_be_inside_the_rehearsal_root(tmp_path: Path) -> None:
    config = {"rehearsal_root": str(tmp_path / "run"), "cycle": str(tmp_path / "run/c")}
    release_rehearsal.check_config(config)
    for key in ("coordination_root", "portfolio_root", "evidence_dest"):
        with pytest.raises(release_rehearsal.RehearsalError, match=key):
            release_rehearsal.check_config(config | {key: str(tmp_path / "live")})


def test_a_scratch_run_may_write_its_shared_cache_store_and_nothing_else_beside_it(
    tmp_path: Path,
) -> None:
    run = tmp_path / "run"
    run.mkdir()
    assert release_rehearsal.writable(run) == [run]
    (run / ".run.json").write_text("{}", encoding="utf-8")
    assert release_rehearsal.writable(run) == [run, tmp_path / "cache-store"]
