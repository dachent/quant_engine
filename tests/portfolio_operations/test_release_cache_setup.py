from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import release_archive  # noqa: E402
import release_cache_setup as setup  # noqa: E402

from test_release_archive import _create, _put, _world  # noqa: E402


@pytest.fixture
def archived(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A workspace whose newest archive holds saved calculations."""

    monkeypatch.setattr(release_archive, "SHARDS", 2)
    world = _world(tmp_path, "a" * 64, "2026-12-18")
    world["root"] = world["workspace"] / "evidence" / "release-archives"
    _create(world)
    return world


def _cycle(tmp: Path, name: str, **more: str) -> tuple[Path, dict[str, str]]:
    cycle = tmp / "run" / "world" / name
    return cycle, {
        "requested_as_of": "2026-12-24",
        "retained_cache_base": str(cycle / "cachebase"),
        "retained_cache_root": str(cycle / "cache"),
        "run": str(cycle / "out"),
        **more,
    }


def _link_dir(link: Path, target: Path) -> None:
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        link.symlink_to(target, target_is_directory=True)


def test_two_cycles_share_one_unpack_by_hard_links(
    archived: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp, unpacked = archived["tmp"], []
    real = release_archive.restore
    monkeypatch.setattr(
        release_archive,
        "restore",
        lambda *a, **k: unpacked.append(1) or real(*a, **k),
    )
    files = []
    for name in ("p1", "p2"):
        cycle, values = _cycle(tmp, name, source_workspace=str(archived["workspace"]))
        setup.prepare({}, values, cycle)
        files.append(cycle / "cachebase" / ".decomposition-index" / "k.json")
    assert unpacked == [1]
    # p2 dropped p1's copy; the store still holds the bytes p2 links to
    assert not files[0].exists() and os.stat(files[1]).st_nlink == 2


def test_no_archive_leaves_the_base_for_preflight_to_refuse(tmp_path: Path) -> None:
    cycle, values = _cycle(tmp_path, "p1", source_workspace=str(tmp_path))
    setup.prepare({}, values, cycle)
    assert not setup.seedable(values) and not (cycle / "cachebase").exists()


def test_only_an_uncommitted_cycle_of_the_same_cutoff_is_dropped(
    tmp_path: Path,
) -> None:
    outside = _put(tmp_path / "outside" / "keep.txt", "k").parent
    cycles = {}
    for name, cutoff in (("old", "2026-12-24"), ("done", "2026-12-24"), ("w", "x")):
        cycle, values = _cycle(tmp_path, name, requested_as_of=cutoff)
        setup.prepare({}, values, cycle)
        cycles[name] = cycle
    for cycle in cycles.values():
        _put(cycle / "cache" / "fit.json", "{}")
        _put(cycle / "out" / "r.json", "{}")
        _put(cycle / "in" / "spec.json", "{}")
    _put(cycles["done"] / "production" / "execute-commit.json", "{}")
    _link_dir(cycles["old"] / "cache" / "link", outside)
    hand_made = _put(tmp_path / "run" / "world" / "nomarker" / "cache" / "f", "x")

    cycle, values = _cycle(tmp_path, "new")
    setup.prepare({}, values, cycle)

    assert not (cycles["old"] / "cache").exists()
    assert not (cycles["old"] / "out").exists()
    assert (cycles["old"] / "in" / "spec.json").exists()
    assert (outside / "keep.txt").exists()
    assert (cycles["done"] / "cache" / "fit.json").exists()
    assert (cycles["w"] / "cache" / "fit.json").exists()
    assert hand_made.exists()


def test_running_an_older_cycle_again_keeps_the_newer_one(tmp_path: Path) -> None:
    old, old_values = _cycle(tmp_path, "old")
    setup.prepare({}, old_values, old)
    new, new_values = _cycle(tmp_path, "new")
    time.sleep(0.05)
    setup.prepare({}, new_values, new)
    kept = _put(new / "cache" / "fit.json", "{}")
    setup.prepare({}, old_values, old)
    assert kept.exists()


def test_a_path_the_config_still_names_and_a_link_are_left(tmp_path: Path) -> None:
    old, old_values = _cycle(tmp_path, "old")
    setup.prepare({}, old_values, old)
    used = _put(old / "out" / "r.json", "{}")
    elsewhere = _put(tmp_path / "elsewhere" / "f", "x")
    _link_dir(old / "cache", elsewhere.parent)
    cycle, values = _cycle(tmp_path, "new")
    setup.prepare({"calendar_attempt_run": str(old / "out")}, values, cycle)
    assert used.exists() and elsewhere.exists() and (old / "cache").exists()


@pytest.mark.parametrize("marker", [{"class": "evidence"}, {"keep": True}])
def test_a_cache_in_a_kept_run_is_refused(
    tmp_path: Path, marker: dict[str, Any]
) -> None:
    cycle, values = _cycle(tmp_path, "p1")
    _put(tmp_path / "run" / ".run.json", json.dumps(marker))
    with pytest.raises(setup.CacheSetupError, match="never swept"):
        setup.prepare({}, values, cycle)


def test_the_disk_floor_refuses_before_anything_is_seeded(
    archived: dict[str, Any],
) -> None:
    cycle, values = _cycle(
        archived["tmp"],
        "p1",
        source_workspace=str(archived["workspace"]),
        free_space_floor_gb="100",
    )
    with pytest.raises(setup.CacheSetupError, match="floor"):
        setup.prepare({}, values, cycle, free_bytes=lambda _p: 99 * setup.GIB)
    assert not cycle.exists()


def test_a_cycle_over_budget_warns_and_counts_a_hard_link_once(tmp_path: Path) -> None:
    one = _put(tmp_path / "a", "x" * 1000)
    os.link(one, tmp_path / "b")
    values = {"scratch_budget_gb": str(1500 / setup.GIB)}
    assert setup.over_budget(values, tmp_path) is None
    _put(tmp_path / "c", "y" * 1000)
    assert "over" in str(setup.over_budget(values, tmp_path))
