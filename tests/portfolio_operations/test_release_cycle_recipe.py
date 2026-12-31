"""The cycle recipe runner: placeholders refuse ambiguity, edits and skips behave."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools"))

import release_cycle_recipe as recipe  # noqa: E402


def test_one_refuses_none_and_several_and_newest_takes_the_last(tmp_path: Path) -> None:
    root = tmp_path.as_posix()
    with pytest.raises(recipe.RecipeError, match="0 files"):
        recipe.expand(f"{{one:{root}/r*}}", {})
    (tmp_path / "r1").mkdir()
    (tmp_path / "r2").mkdir()
    with pytest.raises(recipe.RecipeError, match="2 files"):
        recipe.expand(f"{{one:{root}/r*}}", {})
    assert recipe.expand(f"{{newest:{root}/r*}}", {}) == f"{root}/r2"


def test_placeholders_nest_and_an_unknown_name_is_refused(tmp_path: Path) -> None:
    (tmp_path / "a.json").write_text(json.dumps({"k": {"v": "x"}}), encoding="utf-8")
    values = {"root": tmp_path.as_posix()}
    assert recipe.expand("{json:{root}/a.json::k/v}", values) == "x"
    with pytest.raises(recipe.RecipeError, match="no 'absent'"):
        recipe.expand("{absent}", values)


def test_edit_ops_respect_when_and_replace_exactly_once() -> None:
    document = {"a": "v1", "b": 1, "rows": [{"id": "x", "t": "old 12"}]}
    recipe.edit(
        document,
        [
            {"at": ["a"], "set": "{cutoff}"},
            {"at": ["b"], "delete": True},
            {"at": ["c"], "when": ["absent"], "set": "never"},
            {"at": ["rows", {"id": "x"}, "t"], "replace": ["[0-9]+", "{cutoff}"]},
        ],
        {"cutoff": "D"},
    )
    assert document == {"a": "D", "rows": [{"id": "x", "t": "old D"}]}


def test_a_command_step_is_kept_only_after_it_succeeded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "made.txt"
    codes = [1, 0, 0]

    def fake(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        output.write_text("partial", encoding="utf-8")
        return subprocess.CompletedProcess(argv, codes.pop(0))

    monkeypatch.setattr(recipe.subprocess, "run", fake)
    step = {"id": "s", "tool": "t.py", "args": [], "outputs": [output.as_posix()]}
    values = {"out": tmp_path.as_posix()}
    with pytest.raises(recipe.RecipeError):
        recipe.run_step(step, values)
    assert (
        recipe.run_step(step, values) == "ran"
    )  # the failed run's output is not trusted
    assert recipe.run_step(step, values) == "kept"


def test_the_shipped_recipe_names_real_tools_and_builders() -> None:
    import release_cycle_builders

    builtins = {*recipe.BUILTINS, *release_cycle_builders.BUILDERS}
    steps = recipe.steps(recipe.RECIPE, None, [])
    assert len({s["id"] for s in steps}) == len(steps)
    for step in steps:
        assert step["phase"] in {"inputs", "ledger", "config"}, step["id"]
        if "tool" in step:
            assert (REPO / step["tool"]).is_file(), step["id"]
        if "builtin" in step:
            assert step["builtin"] in builtins, step["id"]
        else:
            assert step["outputs"], step["id"]
