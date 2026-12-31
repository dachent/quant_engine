"""The provider steps decide two things themselves: which gaps run on, and which reviews pass."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import release_provider_steps as steps  # noqa: E402
from release_cache_setup import _remove_tree, default_store  # noqa: E402
from release_cycle_recipe import RecipeError, _har_root  # noqa: E402


def test_only_a_closed_account_gap_runs_to_the_cutoff() -> None:
    gap = "missing weekday statement for a: 2026-06-30 to 2026-12-18"
    base = {
        "sources": [{"as_of_date": "2026-12-18"}],
        "declared_general_exclusions": [
            {"gap": gap, "provenance": "IBKR AccountInformation dateClosed=20260611"},
            {"gap": gap, "provenance": "a holiday"},
        ],
    }
    steps.carry_closed_accounts(base, "2026-12-24")
    found = [row["gap"][-10:] for row in base["declared_general_exclusions"]]
    assert found == ["2026-12-24", "2026-12-18"]


def test_a_review_carries_a_new_warning_is_listed_and_a_fail_stops() -> None:
    books = {
        "1": {"decision": "PASS", "checks": []},
        "2": {"decision": "REVIEW", "checks": [{"check": "I6", "status": "WARN"}]},
    }
    known = {"2": {"checks": ["I6"], "reason": "ok"}}
    arguments, rows, new = steps.identity_arguments(books, known)
    assert arguments == ["--accept-identity-review", "2=ok"]
    assert rows == known and new == []
    books["2"]["checks"].append({"check": "I8", "status": "WARN"})
    arguments, rows, new = steps.identity_arguments(books, known)
    assert arguments[1] == "2=new warning, not reviewed: I6, I8"
    assert rows["2"]["checks"] == ["I6", "I8"] and len(new) == 1
    books["2"]["decision"] = "FAIL"
    with pytest.raises(RecipeError, match="identity check failed"):
        steps.identity_arguments(books, known)


def test_paths_move_only_under_the_old_world() -> None:
    spec = {"a": "C:\\old\\x", "b": ["C:\\older\\x"]}
    assert steps._moved(spec, "C:\\old", "D:\\new") == {
        "a": "D:\\new\\x",
        "b": ["C:\\older\\x"],
    }


def test_the_har_root_follows_the_note_of_the_previous_world(tmp_path: Path) -> None:
    values = {"previous_world": str(tmp_path), "world": "unused"}
    assert _har_root(values) == (tmp_path / "p123-inputs/har-root").as_posix()
    (tmp_path / "p123-inputs").mkdir()
    (tmp_path / "p123-inputs/har-root.txt").write_text("C:/kept/har-root")
    assert _har_root(values) == "C:/kept/har-root"


def test_retained_files_are_linked_and_the_cache_store_is_shared(
    tmp_path: Path,
) -> None:
    source = tmp_path / "old/source-runs/a"
    source.mkdir(parents=True)
    (source / "f").write_text("x")
    (tmp_path / "old/CURRENT.json").write_text("{}")
    steps._carry(tmp_path / "old", tmp_path / "new")
    steps._carry(tmp_path / "old", tmp_path / "new")
    assert (tmp_path / "new/source-runs/a/f").samefile(source / "f")
    assert not (tmp_path / "new/CURRENT.json").samefile(tmp_path / "old/CURRENT.json")
    (tmp_path / "qe/run").mkdir(parents=True)
    (tmp_path / "qe/run/.run.json").write_text("{}")
    cycle = tmp_path / "qe/run/world/p1"
    assert default_store(cycle) == tmp_path / "qe/cache-store"


def test_a_sealed_cache_file_is_removed_and_its_other_link_keeps_the_bytes(
    tmp_path: Path,
) -> None:
    kept, tree = tmp_path / "kept", tmp_path / "cachebase"
    kept.write_text("x")
    tree.mkdir()
    os.link(kept, tree / "entry")
    os.chmod(kept, stat.S_IREAD)
    _remove_tree(tree)
    assert not tree.exists() and kept.read_text() == "x"
