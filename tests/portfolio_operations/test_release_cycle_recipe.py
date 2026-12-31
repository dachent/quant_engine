"""The cycle recipe runner: placeholders refuse ambiguity, edits and skips behave."""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re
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


def test_a_create_only_builder_is_not_run_again_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    def build(step: object, values: object) -> None:
        calls.append(1)
        (tmp_path / "made").write_text("x", encoding="utf-8")

    monkeypatch.setitem(recipe.BUILTINS, "once", build)
    step = {"id": "s", "builtin": "once", "outputs": [(tmp_path / "made").as_posix()]}
    values = {"out": tmp_path.as_posix()}
    assert recipe.run_step(step, values) == "written"
    assert recipe.run_step(step, values) == "kept"
    assert calls == [1]


def test_the_driver_passes_every_named_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import release_driver

    seen: list[list[str]] = []
    monkeypatch.setattr(
        release_driver.release_cycle_recipe, "main", lambda a: seen.append(a) or 0
    )
    release_driver.main(["cycle", "--config", "c", "--cutoff", "D", "--only", "a,b"])
    assert seen[0][-3:] == ["--only", "a", "b"]


def test_the_run_config_is_dated_as_its_manifest_is() -> None:
    steps = {s["id"]: s for s in recipe.steps(recipe.RECIPE, None, [])}
    # a resume on a later day must neither rewrite the manifest nor date the config apart from it
    assert steps["mechanical"]["outputs"] == ["{out}/cycle-manifest.{cycle}.json"]
    assert steps["mechanical"]["args"]["evaluated-on"] == "{evaluated_on}"
    ops = {op["at"][0]: op for op in steps["run-config"]["ops"]}
    for key in ("evaluated_on", "evidence_dest"):
        assert "cycle-manifest.{cycle}.json::evaluated_on}" in ops[key]["set"]


def test_the_workspace_the_run_config_names_is_made(tmp_path: Path) -> None:
    steps = {s["id"]: s for s in recipe.steps(recipe.RECIPE, None, [])}
    recipe.run_step(steps["workspace"], {"out": tmp_path.as_posix()})
    named = {op["at"][0]: op.get("set") for op in steps["run-config"]["ops"]}
    assert named["build_portfolio_root"] == "{world}/ws/dataPortfolio"
    assert (tmp_path / "ws/dataPortfolio").is_dir()


def test_the_shipped_recipe_names_real_tools_and_builders() -> None:
    import release_cycle_builders

    builtins = {*recipe.BUILTINS, *release_cycle_builders.BUILDERS}
    steps = recipe.steps(recipe.RECIPE, None, [])
    assert len({s["id"] for s in steps}) == len(steps)
    for step in steps:
        assert step["phase"] in {"inputs", "plan", "ledger", "config"}, step["id"]
        if "tool" in step:
            assert (REPO / step["tool"]).is_file(), step["id"]
        if "builtin" in step:
            assert step["builtin"] in builtins, step["id"]
        else:
            assert step["outputs"], step["id"]


def test_values_that_follow_from_the_previous_cycle_are_not_typed(
    tmp_path: Path,
) -> None:
    old = tmp_path / "old"
    old.mkdir()
    (old / "m.json").write_text(json.dumps({"cutoff": "2001-03-02"}), encoding="utf-8")
    run = tmp_path / "run.json"
    run.write_text(
        json.dumps({"cycle_manifest": (old / "m.json").as_posix(), "cycle": "c"}),
        encoding="utf-8",
    )
    config = {"world": (tmp_path / "new/world").as_posix(), "previous_run": str(run)}
    values = recipe.context(config, "2001-03-09")
    assert values["qsi_previous_end"] == "2001-03-02"
    assert values["tt_min_capture_date"] == "2001-03-10"
    assert values["matrixport_previous_spec"].endswith(
        "old/dataMatrixport/mx-spec-0302.json"
    )
    assert values["har_root"].endswith("old/p123-inputs/har-root")
    assert values["statement_stage_root"].endswith("new/stage")
    assert recipe.context({**config, "har_root": "h"}, "2001-03-09")["har_root"] == "h"


def test_no_step_reads_what_a_later_step_writes() -> None:
    def norm(text: str) -> str:
        return text.replace("{world}", "{out}").split("*")[0].rstrip("/")

    steps = recipe.steps(recipe.RECIPE, None, [])
    for n, step in enumerate(steps):
        read = {norm(v) for v in _values(step) if isinstance(v, str) and "{world}" in v}
        for later in steps[n + 1 :]:
            written = [later.get("to", ""), *later.get("outputs", ())]
            for path in (norm(w) for w in written if w.startswith("{out}/")):
                folder = path.rsplit("/", 1)[0]
                named = {path} if folder in {"{out}", "{out}/in"} else {path, folder}
                assert not read & named, f"{step['id']} reads {later['id']}'s output"


def test_a_carried_folder_leaves_session_secrets_behind(tmp_path: Path) -> None:
    import release_cycle_builders

    source = tmp_path / "old"
    (source / "sub").mkdir(parents=True)
    for name in ("kept.csv", "sub/a_cookies_1.json", "sub/capture.har"):
        (source / name).write_text("x", encoding="utf-8")
    release_cycle_builders.carry_tree(
        {"from": "{root}/old", "to": "{root}/new", "exclude": ["*cookies*", "*.har"]},
        {"root": tmp_path.as_posix()},
    )
    carried = [p.name for p in (tmp_path / "new").rglob("*") if p.is_file()]
    assert carried == ["kept.csv"]


def test_an_absent_optional_input_is_left_out_and_warned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import release_prepare_cycle

    seen: list[list[str]] = []
    monkeypatch.setattr(release_prepare_cycle, "parser", lambda: _Parser(seen))
    monkeypatch.setattr(release_prepare_cycle, "build", lambda _: None)
    step = {
        "id": "m",
        "args": {"cutoff": "D"},
        "optional": {"zero-financing": f"{{newest:{tmp_path.as_posix()}/zf-*}}"},
    }
    recipe.step_mechanical(step, {})
    assert seen == [["--cutoff=D"]]
    assert "without --zero-financing" in capsys.readouterr().out


class _Parser:
    def __init__(self, seen: list[list[str]]) -> None:
        self.seen = seen

    def parse_args(self, argv: list[str]) -> None:
        self.seen.append(argv)


# a date, a money figure or an account/entity number: such a value belongs to a declaration or a capture
_TYPED = re.compile(
    r"20\d\d-\d\d-\d\d|20\d{6}|\b\d+\.\d\d\b|\b\d{1,3}(,\d{3})+\b|\d{5,}"
)


def _values(node: object) -> list[object]:
    if isinstance(node, dict):
        return [v for item in node.values() for v in _values(item)]
    if isinstance(node, list):
        return [v for item in node for v in _values(item)]
    return [node]


@pytest.mark.parametrize(
    "name",
    [
        "contracts/release-cycle-recipe-v1.json",
        "contracts/release-producers-v1.json",
        "tools/release_cycle_recipe.py",
        "tools/release_cycle_builders.py",
        "tools/release_strategy_evidence.py",
        "tools/release_prepare_cycle.py",
    ],
)
def test_no_typed_date_money_or_account_literal(name: str) -> None:
    text = (REPO / name).read_text(encoding="utf-8")
    if name.endswith(".json"):
        values = _values(json.loads(text))
    else:
        values = [
            node.value
            for node in ast.walk(ast.parse(text))
            if isinstance(node, ast.Constant)
        ]
    typed = [
        v
        for v in values
        if (isinstance(v, str) and _TYPED.search(v))
        or (type(v) is int and abs(v) >= 10000)
        or (type(v) is float and v != round(v, 1))
    ]
    # the one written money value: the builder refuses anything but a zero balance
    assert [v for v in typed if v != "0.00"] == []


def test_a_rehearsal_points_the_release_roots_at_its_mirror() -> None:
    steps = {s["id"]: s for s in recipe.steps(recipe.RECIPE, None, [])}
    ops = [
        op
        for op in steps["run-config"]["ops"]
        if op["at"][0] in ("rehearsal_root", "portfolio_root", "coordination_root")
    ]
    live = {"portfolio_root": "L/dataPortfolio", "coordination_root": "L/releases"}
    values = {"rehearsal_root": "R", "mirror": "R/mirror/dataPortfolio"}
    assert recipe.edit(dict(live), ops, values) == {
        "rehearsal_root": "R",
        "portfolio_root": "R/mirror/dataPortfolio",
        "coordination_root": "R/mirror/dataPortfolio/releases-refresh-2026",
    }
    # a run config made from a rehearsal's does not stay a rehearsal
    assert recipe.edit({**live, "rehearsal_root": "R"}, ops, {}) == live


def test_latest_generations_picks_the_newest_covering_the_cutoff_before_any_record(
    tmp_path: Path,
) -> None:
    import release_cycle_builders as builders

    world = tmp_path / "world"
    for name, as_of, end in (
        ("old", "2001-03-03", "2001-03-02"),
        ("new", "2001-03-10", "2001-03-09"),
        ("short", "2001-03-11", "2001-03-05"),
    ):
        folder = world / "dataX/generations" / name
        folder.mkdir(parents=True)
        (folder / "generation.json").write_text(
            json.dumps(
                {
                    "verification": "VERIFIED",
                    "as_of_date": as_of,
                    "coverage": {"observed_end": end},
                }
            ),
            encoding="utf-8",
        )
    provider = {
        "finality_source": "CYCLE_MANIFEST_NATIVE",
        "qualification": "STAGED_COMPLETE",
        "root": {"root_key": "world", "relative": "dataX"},
    }
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps({"providers": {"x": provider}}), encoding="utf-8")
    run = tmp_path / "run.json"
    run.write_text(json.dumps({"cycle_manifest": str(manifest)}), encoding="utf-8")
    values = {
        "previous_run": str(run),
        "out": str(world),
        "data_root": str(tmp_path),
        "cutoff": "2001-03-09",
        "evaluated_on": "2001-03-12",
    }
    builders.latest_generations({"to": str(tmp_path / "g.json")}, values)
    assert json.loads((tmp_path / "g.json").read_bytes()) == {"x": "new"}


def test_settings_move_one_step_on_from_the_previous_cycle(tmp_path: Path) -> None:
    ops = [
        {"input": "eu_port", "epoch_path": "E10"},
        {"input": "aif_port", "epoch_path": "E12"},
        {"epoch_path": "cutoff_epoch_E8"},
    ]
    spec = tmp_path / "derive-spec-F.json"
    spec.write_text(json.dumps({"recipe": {"strategies": [{"ops": ops}]}}))
    values = {
        "cutoff": "2001-03-16",
        "previous_mva_bridges": "x/audit-bridges-F.json",
        "previous_mva_spec": spec.as_posix(),
    }
    found = recipe.following_settings(values, "2001-03-09")  # a Friday
    assert found["mva_start"] == "2001-03-12"
    assert found["mva_tag"] == "G"
    assert (found["eu_epoch"], found["aif_epoch"]) == ("E11", "E13")
    assert found["qsi_epoch"] == "cutoff_epoch_E9"


def test_what_a_cycle_used_is_carried_to_the_next(tmp_path: Path) -> None:
    values = {"world": str(tmp_path), "grizzly_capture": "g", "cutoff": "2001-03-09"}
    recipe.record_settings(values)
    assert recipe.carried_settings(str(tmp_path)) == {"grizzly_capture": "g"}


def test_a_release_is_not_built_from_unmerged_code(tmp_path: Path) -> None:
    with pytest.raises(recipe.RecipeError, match="not a git checkout"):
        recipe.require_frozen_code(tmp_path)
