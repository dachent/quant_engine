"""RELEASE-DRIVER-001 block B8: the staging group of the shipped stage graph.

The graph starts at ``cycle-resolve`` and stages provenance, the ledger and the baseline from specs the
committed builders write, before ``selected-inputs`` and the pre-chain. These tests read the shipped graph
and the committed tools' own ``--help`` (no private import): every flag a stage passes is one its tool
declares, every flag the tool requires is passed, the stages are ordered and closed under ``requires``,
the offline plan prints them, and the real ``cycle-resolve``, ``ledger-spec`` and ``ledger`` stages run
over the synthetic seven-provider world the ledger-spec end-to-end test builds.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

import pytest
from quant_engine.core import render_reuse_authorized

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import release_driver as driver  # noqa: E402
import pass26_commands  # noqa: E402
from test_release_driver import _git, world  # noqa: E402,F401  (pytest fixture)
from test_release_ledger_spec_e2e import real_cycle  # noqa: E402

SHIPPED = REPO_ROOT / "ops" / "mvp2-release" / "release-stages.json"
STAGING = (
    "cycle-seeds",
    "cycle-resolve",
    "provenance-spec",
    "provenance",
    "ledger-spec",
    "ledger",
    "baseline-spec",
    "baseline",
    "attribution-spec",
)
# the implementation builders run after the ledger they bind and before the preparation spec that pins them
IMPLEMENTATION = ("implementation-reconciliation", "implementation-return-attribution")
# stages whose tool and flags are checked against the tool's own --help
TOOL_STAGES = (
    *STAGING,
    *IMPLEMENTATION,
    "selected-build",
    "pre-chain",
    "calendar-seed",
    "calendar-authority",
    "prep-spec",
    "post-commit-verify",
)
# what the first stage writes under the cycle: the carried seeds and the spec template
CYCLE_SEEDS = ("attribution-spec-template.json",)
NEW_CONFIG_KEYS = (
    "predecessor_selected_inputs",
    "predecessor_selected_inputs_sha256",
    "predecessor_prep_spec",
    "predecessor_prep_spec_sha256",
    "rebind_cutoff",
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
    "implementation_model_book_perf",
    "prep_pins",
    "prep_pin_root_key",
    "prep_pin_root",
    "prep_dirs",
    "prep_omit",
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
)


def _shipped() -> dict[str, Any]:
    return json.loads(SHIPPED.read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _stage(stage_id: str) -> dict[str, Any]:
    return next(s for s in _shipped()["stages"] if s["id"] == stage_id)


@pytest.fixture
def pass26(tmp_path: Path) -> Path:
    pass26_commands.write(tmp_path)
    return tmp_path


# -- the flags of every stage tool are the tool's own ---------------------------------------


def _tokens(stage: dict[str, Any], *, optional: bool) -> list[str]:
    out: list[str] = []
    for item in stage["argv"]:
        if isinstance(item, str):
            out.append(item)
        elif optional:
            out.extend(item["args"])
    return out


def _help(script: str, subcommand: list[str]) -> str:
    done = subprocess.run(
        [sys.executable, str(REPO_ROOT / "tools" / script), *subcommand, "--help"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, (script, done.stderr[-300:])
    return done.stdout


def _declared_flags(text: str) -> set[str]:
    """Flags the tool lists in its options section (not the ones its prose mentions)."""

    return set(re.findall(r"^ {2}(?:-\w, )?(--[\w-]+)", text, flags=re.MULTILINE))


def _required_flags(text: str) -> set[str]:
    """Flags that sit outside every bracket in the usage line: the tool refuses without them."""

    usage = text.split("\n\n", 1)[0]
    depth, plain = 0, []
    for char in usage:
        depth += char == "["
        plain.append(char if depth == 0 else " ")
        depth -= char == "]"
    return set(re.findall(r"--[\w-]+", "".join(plain)))


@pytest.mark.parametrize("stage_id", TOOL_STAGES)
def test_every_flag_a_stage_passes_is_one_its_tool_declares_and_every_required_one_is_passed(
    stage_id: str,
) -> None:
    stage = _stage(stage_id)
    tokens = _tokens(stage, optional=True)
    assert tokens[0] == "{python}"
    match = re.fullmatch(r"\{tools\}/([\w.]+\.py)", tokens[1])
    assert match is not None, tokens[1]
    script = match.group(1)
    assert (REPO_ROOT / "tools" / script).is_file()
    subcommand = [tokens[2]] if not tokens[2].startswith(("--", "{")) else []
    text = _help(script, subcommand)
    # a bare "--" ends the tool's own flags: what follows is another command's argv
    own = tokens[: tokens.index("--")] if "--" in tokens else tokens
    used = {token for token in own if token.startswith("--")}
    assert used <= _declared_flags(text), sorted(used - _declared_flags(text))
    always = {
        token for token in _tokens(stage, optional=False) if token.startswith("--")
    }
    assert _required_flags(text) <= always, sorted(_required_flags(text) - always)


def test_the_flag_reader_tells_required_from_optional() -> None:
    text = "usage: t.py [-h] --need A [--maybe B] [--group [--inner X]] --also C\n\noptions:\n  -h, --help  x\n  --need A\n"
    assert _required_flags(text) == {"--need", "--also"}
    assert _declared_flags(text) == {"--help", "--need"}


# -- order and closure ---------------------------------------------------------------------


def _closure(stage_id: str) -> set[str]:
    stages = {s["id"]: s for s in _shipped()["stages"]}
    seen: set[str] = set()
    todo = [stage_id]
    while todo:
        for required in stages[todo.pop()].get("requires", []):
            if required not in seen:
                seen.add(required)
                todo.append(required)
    return seen


def test_the_staging_group_comes_first_in_the_order_stage_p23_ran_it() -> None:
    ids = [s["id"] for s in _shipped()["stages"]]
    # the builders of the ledger-bound implementation seeds sit between the ledger and the baseline spec
    at = ids.index("ledger") + 1
    assert ids[at : at + 2] == list(IMPLEMENTATION)
    for builder in IMPLEMENTATION:
        assert "ledger" in _closure(builder) and builder in _closure("prep-spec")
    ids = [i for i in ids if i not in IMPLEMENTATION]
    # stage_p23.sh: provenance, ledger, baseline, then selected inputs and the pre-chain; each spec
    # builder runs just before the stage tool that reads its output
    assert ids[: len(STAGING) + 3] == [
        *STAGING,
        "selected-build",
        "selected-inputs",
        "pre-chain",
    ]
    # the calendar authority comes before the preparation spec that pins it, the spec before the run
    assert ids[ids.index("pre-chain") + 1 : ids.index("attended") + 1] == [
        "calendar-seed",
        "calendar-authority",
        "prep-spec",
        "attended",
    ]
    assert "prep-spec" in _closure("attended") and "pre-chain" in _closure("prep-spec")
    assert "selected-build" in _closure("pre-chain")
    for earlier, later in zip(STAGING, STAGING[1:]):
        assert earlier in _closure(later), (earlier, later)
    assert set(STAGING) <= _closure("selected-inputs")
    assert set(STAGING) <= _closure("pre-chain")


def test_a_stage_requires_every_stage_whose_output_it_reads() -> None:
    graph = _shipped()
    names = {**graph["paths"]}

    def reaches(template: str) -> set[str]:
        out: set[str] = set()
        todo = re.findall(r"\{(\w+)\}", template)
        while todo:
            name = todo.pop()
            if name in out:
                continue
            out.add(name)
            todo += re.findall(r"\{(\w+)\}", names.get(name, ""))
        return out

    produced: dict[str, str] = {}
    for stage in graph["stages"]:
        for output in stage.get("outputs", []):
            for name in re.findall(r"\{(\w+)\}", output):
                if name in names or name == "resolved_cycle":
                    produced.setdefault(name, stage["id"])
    assert {
        "resolved_cycle",
        "prov",
        "ledger_spec",
        "ledger_out",
        "baseline_spec",
    } <= set(produced)
    for stage_id in (
        *STAGING,
        "selected-build",
        "prep-spec",
        "attended",
        "calendar-authority",
    ):
        stage = _stage(stage_id)
        used: set[str] = set()
        for template in [
            *stage.get("inputs", []),
            *[t for t in _tokens(stage, optional=True)],
        ]:
            used |= reaches(template)
        for name, producer in produced.items():
            # the calendar authority is an explicit stage's output the run pins by sha256 (the seed of a
            # first attempt is operator-supplied), so no stage requires it
            if name == "calendar_authority":
                continue
            if name in used and producer != stage_id:
                assert producer in _closure(stage_id), (stage_id, name, producer)


def test_the_calendar_authority_is_an_explicit_stage_nothing_requires() -> None:
    stage = _stage("calendar-authority")
    assert stage["explicit"] is True
    assert not [
        s["id"]
        for s in _shipped()["stages"]
        if "calendar-authority" in s.get("requires", [])
    ]
    # a default run never authors it (it needs a first attempt's staged run): see the offline plan test
    assert "{calendar_authority}" in stage["outputs"]
    assert "{calendar_authority}.receipt.json" in stage["outputs"]


def test_a_change_of_the_required_interpreter_invalidates_every_stage_binding(
    pass26: Path,
) -> None:
    # a receipt kept from a run under another interpreter contract must not verify under this one
    config = json.loads((pass26 / "pass26-run.json").read_text(encoding="utf-8"))
    graph = _shipped()
    changed = {**graph, "required_python": "3.13"}
    stage = graph["stages"][0]["id"]
    before = driver.Run(config, graph, offline=True).stage_binding(stage)
    after = driver.Run(config, changed, offline=True).stage_binding(stage)
    assert before != after


def test_staging_stages_write_only_under_the_cycle_and_in_every_ceremony(
    pass26: Path,
) -> None:
    config = json.loads((pass26 / "pass26-run.json").read_text(encoding="utf-8"))
    run = driver.Run(config, _shipped(), offline=True)
    cycle = Path(config["cycle"])
    for stage_id in (
        *STAGING,
        "selected-build",
        "prep-spec",
        "calendar-seed",
        "calendar-authority",
    ):
        stage = _stage(stage_id)
        assert "only_ceremony" not in stage and "only_mode" not in stage
        written = driver._claimed_outputs(run, stage)
        assert written
        for path in written:
            assert driver._inside(path, cycle), (stage_id, path)


def test_the_new_config_keys_are_documented() -> None:
    text = (REPO_ROOT / "docs" / "release-driver.md").read_text(encoding="utf-8")
    for key in NEW_CONFIG_KEYS:
        assert f"`{key}`" in text, key


def test_the_pre_chain_runs_the_committed_tool_not_a_pinned_script() -> None:
    stage = _stage("pre-chain")
    assert "pinned_script" not in stage
    assert stage["argv"][1] == "{tools}/release_pre_chain.py"
    assert not any("pinned_script" in s for s in _shipped()["stages"])


# -- offline plan --------------------------------------------------------------------------


def _plan(directory: Path, *extra: str) -> tuple[int, str]:
    import contextlib
    import io

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = driver.main(
            [
                "plan",
                "--offline",
                "--config",
                str(directory / "pass26-run.json"),
                "--ids",
                str(directory / "pass26-ids.json"),
                *extra,
            ]
        )
    return code, out.getvalue()


def test_the_offline_plan_prints_every_staging_stage_without_reading_the_run(
    pass26: Path,
) -> None:
    code, printed = _plan(pass26, "--through", "pre-chain")
    assert code == 0
    lines = {line.split(":", 1)[0]: line for line in printed.splitlines()}
    for stage_id in (*STAGING, "selected-inputs", "pre-chain"):
        assert stage_id in lines, stage_id
    assert "<" not in printed
    # the builders get ids and paths from the configuration and the cycle, never from a typed id
    assert "--out-root" in lines["ledger-spec"]
    assert "--root baseline-sources=" in lines["baseline-spec"]
    assert "--provenance-generation" in lines["baseline-spec"]
    code, printed = _plan(pass26, "--only", "calendar-authority")
    assert code == 0 and "release_hwm_calendar.py author" in printed
    ids = json.loads((pass26 / "pass26-ids.json").read_text(encoding="utf-8"))
    assert f"--resolved-cycle-sha256 {ids['resolved_cycle_sha256']}" in printed


def test_a_default_offline_plan_leaves_the_explicit_calendar_stage_out(
    pass26: Path,
) -> None:
    code, printed = _plan(pass26, "--through", "lane-real")
    assert code == 0 and not any(
        line.startswith("calendar-authority:") for line in printed.splitlines()
    )


def test_optional_groups_are_omitted_when_the_run_does_not_configure_them(
    pass26: Path,
) -> None:
    config = json.loads((pass26 / "pass26-run.json").read_text(encoding="utf-8"))
    del config["baseline_roots"]
    (pass26 / "pass26-run.json").write_text(json.dumps(config), encoding="utf-8")
    code, printed = _plan(pass26, "--only", "baseline-spec")
    assert (
        code == 0
        and "--root" not in printed
        and "--declared-inputs-path" not in printed
    )
    config["baseline_declared_inputs_path"] = "x/declared.json"
    config["baseline_cost_root_id"] = "cost-x"
    config["baseline_roots"] = {"b": "{cycle}/in/b", "a": "/tmp/a"}
    (pass26 / "pass26-run.json").write_text(json.dumps(config), encoding="utf-8")
    code, printed = _plan(pass26, "--only", "baseline-spec")
    assert "--declared-inputs-path x/declared.json" in printed
    assert "--cost-root-id cost-x" in printed
    # one group per entry, in key order, templates expanded
    assert printed.index("--root a=/tmp/a") < printed.index("--root b=C:/Dev/scratch")


def test_the_offline_plan_binds_no_release_inputs_and_shows_where_they_are(
    pass26: Path,
) -> None:
    code, printed = _plan(pass26, "--only", "lane-real")
    assert code == 0
    assert "/in/release-inputs/acceptance/expected-baseline.json" in printed.replace(
        "\\", "/"
    )


# -- driver mechanics the stages use ------------------------------------------------------


def test_for_each_refuses_a_map_that_is_not_an_object(world: dict[str, Any]) -> None:  # noqa: F811
    config = json.loads(world["config"].read_text(encoding="utf-8"))
    config["baseline_roots"] = "a"
    run = driver.Run(config, {"paths": {}, "derive": {}, "stages": []})
    stage = {
        "argv": [
            "{python}",
            "x.py",
            {
                "for_each": "baseline_roots",
                "args": ["--root", "{each_key}={each_value}"],
            },
        ]
    }
    with pytest.raises(driver.Refusal):
        driver.stage_argv(run, stage)


def test_file_sha256_derives_the_digest_of_a_file_an_earlier_stage_wrote(
    world: dict[str, Any],  # noqa: F811
) -> None:
    from test_release_driver import _drive, _graph, _write_stage

    target = world["tmp"] / "out.txt"
    graph = _graph(
        world,
        [
            {
                "id": "one",
                "outputs": [str(target)],
                "argv": _write_stage(str(target), "abc"),
            },
            {
                "id": "two",
                "requires": ["one"],
                "outputs": [str(world["tmp"] / "two.txt")],
                "argv": [
                    "{python}",
                    "-c",
                    "import sys;open(sys.argv[1],'w').write(sys.argv[2])",
                    str(world["tmp"] / "two.txt"),
                    "{out_sha}",
                ],
            },
        ],
        derive={"out_sha": {"file_sha256": str(target)}},
    )
    assert _drive(world, graph) == 0
    assert (world["tmp"] / "two.txt").read_text(encoding="utf-8") == hashlib.sha256(
        b"abc"
    ).hexdigest()


# -- the real stages over the synthetic seven-provider world ------------------------------


def _copy_repo(destination: Path) -> None:
    """A committed copy of the files the staging tools read from their checkout."""

    def ignore(_: str, names: list[str]) -> list[str]:
        return [n for n in names if n in ("__pycache__", ".pytest_cache")]

    for relative in (
        "tools",
        "schemas",
        "contracts",
        "docs/analytics",
        "docs/decisions",
        "acceptance",
    ):
        source = REPO_ROOT / relative
        if source.is_dir():
            shutil.copytree(source, destination / relative, ignore=ignore)
    shutil.copy2(REPO_ROOT / ".gitignore", destination / ".gitignore")
    graph = destination / "ops" / "mvp2-release"
    graph.mkdir(parents=True)
    _git(destination, "init", "-q")
    _git(destination, "add", "-A")
    _git(destination, "commit", "-q", "-m", "frozen")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def staged(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Any]]:
    base = tmp_path_factory.mktemp("staging")
    # the contract validator reads the accepted history commit with `git show`: the copy borrows the
    # objects of this checkout instead of cloning it
    objects = _git(
        REPO_ROOT, "rev-parse", "--path-format=absolute", "--git-path", "objects"
    )
    patch = pytest.MonkeyPatch()
    patch.setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", objects)
    # the stage tools run in the copy: they must leave its tree clean (no bytecode)
    patch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    cycle_world = real_cycle(base / "world")
    repo = base / "repo"
    repo.mkdir()
    _copy_repo(repo)
    cycle = cycle_world["out"]
    roots_file = base / "roots.json"
    roots_file.write_text(
        json.dumps({key: str(path) for key, path in cycle_world["roots"].items()}),
        encoding="utf-8",
    )
    prov_spec = base / "provenance-seed-spec.json"
    prov_spec.write_text("{}", encoding="utf-8")
    graph = _shipped()
    # the provenance stage reads a hand-made spec (no committed builder): stand in for the staging
    # tool by placing the generation the ledger-spec fixture staged, where the stage's output lies
    for stage in graph["stages"]:
        if stage["id"] == "cycle-seeds":
            # release_cycle_seeds.py has its own tests; this fixture has no release-inputs root
            stage.pop("release_inputs")
            stage["argv"] = [
                "{python}",
                "-c",
                "import sys,pathlib;c=pathlib.Path(sys.argv[1]);"
                "[((c/n).parent.mkdir(parents=True,exist_ok=True),(c/n).write_text('{}'))"
                " for n in sys.argv[2:]]",
                "{cycle}",
                *CYCLE_SEEDS,
            ]
        if stage["id"] == "provenance":
            stage["argv"] = [
                "{python}",
                "-c",
                "import shutil,sys,pathlib;s=pathlib.Path(sys.argv[1]);"
                "shutil.copytree(s,pathlib.Path(sys.argv[2])/'generations'/s.name)",
                str(cycle_world["provenance"]),
                "{prov}",
            ]
    graph_path = base / "graph.json"
    graph_path.write_text(json.dumps(graph), encoding="utf-8")
    config = {
        "repo_root": str(repo),
        "python": sys.executable,
        "cycle": str(cycle),
        "run": str(cycle / "out"),
        "code_commit": _git(repo, "rev-parse", "HEAD"),
        "mode": "release",
        "ceremony": "full",
        "requested_as_of": cycle_world["manifest"]["cutoff"],
        "evaluated_on": cycle_world["manifest"]["evaluated_on"],
        "cycle_manifest": str(cycle_world["manifest_path"]),
        "cycle_manifest_sha256": _sha(cycle_world["manifest_path"]),
        "cycle_roots_file": str(roots_file),
        "resolved_cycle": str(cycle / "in" / "resolved-cycle.json"),
        "provenance_spec": str(prov_spec),
        "provenance_spec_sha256": _sha(prov_spec),
        "predecessor_ledger_spec": str(cycle_world["predecessor_path"]),
        "predecessor_ledger_spec_sha256": _sha(cycle_world["predecessor_path"]),
    }
    config_path = base / "run.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    try:
        yield {
            "base": base,
            "cycle": cycle,
            "graph": graph_path,
            "config": config_path,
            "values": config,
            "world": cycle_world,
        }
    finally:
        patch.undo()


def _run(staged: dict[str, Any], *args: str) -> int:
    return driver.main(
        [
            args[0],
            "--config",
            str(staged["config"]),
            "--graph",
            str(staged["graph"]),
            *args[1:],
        ]
    )


def test_a_wrong_cycle_manifest_pin_is_refused_before_the_resolver_runs(
    staged: dict[str, Any],
) -> None:
    config = dict(staged["values"], cycle_manifest_sha256="0" * 64)
    path = staged["base"] / "run-bad-pin.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    code = driver.main(
        [
            "run",
            "--config",
            str(path),
            "--graph",
            str(staged["graph"]),
            "--only",
            "cycle-resolve",
        ]
    )
    assert code == 2
    assert not (staged["cycle"] / "in" / "resolved-cycle.json").exists()


def test_the_real_cycle_resolve_ledger_spec_and_ledger_stages_run_in_order(
    staged: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(staged, "check", "--through", "ledger") == 0
    assert _run(staged, "run", "--through", "ledger") == 0
    out = capsys.readouterr().out
    for stage_id in ("cycle-resolve", "provenance", "ledger-spec", "ledger"):
        assert f"{stage_id}: ok" in out, out
    cycle = staged["cycle"]
    resolved = json.loads(
        (cycle / "in" / "resolved-cycle.json").read_text(encoding="utf-8")
    )
    assert (
        resolved["cycle_manifest_sha256"] == staged["values"]["cycle_manifest_sha256"]
    )
    spec = json.loads((cycle / "ledger-spec.json").read_text(encoding="utf-8"))
    provenance = next((cycle / "prov" / "generations").iterdir())
    assert spec["provenance"]["generation_id"] == provenance.name
    (generation,) = list((cycle / "ledger" / "generations").iterdir())
    assert (generation / "provider-ledger.json").is_file()
    # the next stage derives its ids from what these wrote and refuses a spec that names another
    state = json.loads((cycle / driver.STATE_NAME).read_text(encoding="utf-8"))
    assert [
        state["stages"][i]["status"]
        for i in ("cycle-resolve", "provenance", "ledger-spec", "ledger")
    ] == ["ok"] * 4
    # every process stage got its own timing log and a summary of it (#882)
    for stage_id in ("provenance", "ledger-spec", "ledger"):
        record = state["stages"][stage_id]
        assert Path(record["timing_log"]).parent == cycle / "stage-timing"
        assert record["receipts_mode"] == driver.DEFAULT_RECEIPT_MODE == "persist"
        assert set(record["timing_summary"]["verifier_calls"]) == {
            "financial_outcomes",
            "product_authority",
        }
    # a second run keeps them; a changed input of a finished stage is refused
    assert _run(staged, "run", "--through", "ledger") == 0
    roots = Path(staged["values"]["cycle_roots_file"])
    original = roots.read_bytes()
    roots.write_bytes(original + b"\n")
    try:
        assert _run(staged, "run", "--through", "ledger") == 2
    finally:
        roots.write_bytes(original)


def test_a_ledger_spec_that_names_another_provenance_generation_is_refused(
    staged: dict[str, Any],
) -> None:
    assert _run(staged, "run", "--through", "ledger") == 0
    run = driver.load_run(staged["config"], staged["graph"])
    stage = run.stage("ledger")
    driver.check_bound_ids(
        run, stage
    )  # the spec this run built names this run's provenance
    spec_path = staged["cycle"] / "ledger-spec.json"
    original = spec_path.read_bytes()
    provenance = run.derive("provenance_id")
    spec_path.write_bytes(original.replace(provenance.encode(), b"f" * len(provenance)))
    try:
        with pytest.raises(driver.Refusal, match="does not bind"):
            driver.check_bound_ids(run, stage)
        assert _run(staged, "run", "--only", "ledger", "--replace") == 2
    finally:
        spec_path.write_bytes(original)


# -- B4 stages: selected-inputs and the attended preparation spec -----------------------------


def test_the_offline_plan_prints_the_selected_and_prep_spec_stages(
    pass26: Path,
) -> None:
    code, printed = _plan(pass26, "--through", "attended")
    assert code == 0
    lines = {line.split(":", 1)[0]: line for line in printed.splitlines()}
    selected, prep = lines["selected-build"], lines["prep-spec"]
    ids = json.loads((pass26 / "pass26-ids.json").read_text(encoding="utf-8"))
    config = json.loads((pass26 / "pass26-run.json").read_text(encoding="utf-8"))
    # the frozen code identity is passed in, never read from git by the tool
    assert f"--commit {config['code_commit']}" in selected
    for flag, value in (
        ("--baseline-id", ids["baseline_id"]),
        ("--history-id", ids["history_id"]),
        ("--attribution-id", ids["attribution_id"]),
    ):
        assert f"{flag} {value}" in prep
    assert "--calendar-authority" in prep and "--selected-inputs" in prep
    # optional inputs are absent unless the run names them
    for absent in ("--pin", "--dir", "--omit", "--factors-bundle", "--rebind-cutoff"):
        assert absent not in prep and absent not in selected


def test_optional_prep_spec_inputs_become_arguments_when_configured(
    pass26: Path,
) -> None:
    config = json.loads((pass26 / "pass26-run.json").read_text(encoding="utf-8"))
    config.update(
        {
            "weekly_gap_fill_spec": "data:gap/weekly.json@" + "a" * 64,
            "vendor_gap_fills": "data:gap/vendor.json@" + "b" * 64,
            "factors_bundle": "factors-x",
            "style_bundle_id": "c" * 64,
            "prep_pins": {"base_factor_file": "data:bf.json@" + "d" * 64},
            "prep_dirs": {"sleeve_facts.quantbase_source_dir": "data:qb"},
            "prep_omit": ["model_vs_actual_input", "authority_notes"],
            "rebind_cutoff": "true",
        }
    )
    (pass26 / "pass26-run.json").write_text(json.dumps(config), encoding="utf-8")
    code, printed = _plan(pass26, "--only", "prep-spec")
    assert code == 0
    assert "--pin weekly_gap_fill_spec=data:gap/weekly.json@" + "a" * 64 in printed
    assert "--pin vendor_gap_fills=data:gap/vendor.json@" + "b" * 64 in printed
    assert "--pin model_vs_actual_input" not in printed
    assert "--factors-bundle factors-x" in printed
    assert "--style-bundle-id " + "c" * 64 in printed
    assert "--pin base_factor_file=data:bf.json@" + "d" * 64 in printed
    # a directory field is replaced with --dir, never --pin (a pin turns the path into a file object)
    assert "--dir sleeve_facts.quantbase_source_dir=data:qb" in printed
    assert (
        "--omit authority_notes" in printed
        and "--omit model_vs_actual_input" in printed
    )
    assert "--rebind-cutoff" in printed


def test_selected_inputs_must_name_this_runs_ledger_generation_and_follow_its_builder() -> (
    None
):
    stage = _stage("selected-inputs")
    assert stage["requires"] == ["selected-build", "attribution-spec"]
    assert ["{selected_inputs}", "{cycle_ledger_id}"] in stage["bound_ids"]
    assert _stage("selected-build")["outputs"] == ["{selected_inputs}"]
    assert _stage("prep-spec")["outputs"] == ["{preparation_spec}"]
    # the prep spec is pinned to the calendar authority the attended run pins (same key, same pin)
    pins = [tuple(item) for item in _stage("prep-spec")["pinned_inputs"]]
    assert ("{calendar_authority}", "{calendar_authority_sha256}") in pins
    assert ("{calendar_authority}", "{calendar_authority_sha256}") in [
        tuple(item) for item in _stage("attended")["pinned_inputs"]
    ]


def test_a_stage_refuses_a_release_inputs_set_lacking_a_file_it_reads(
    world: dict[str, Any],  # noqa: F811
    tmp_path: Path,
) -> None:
    from quant_engine.core.release_inputs import build_manifest

    root = tmp_path / "ri"
    baseline = root / driver.BASELINE_INPUT
    baseline.parent.mkdir(parents=True)
    baseline.write_text("{}\n", encoding="utf-8")
    config = json.loads(world["config"].read_text(encoding="utf-8"))
    _, pin = build_manifest(root, [driver.BASELINE_INPUT], cutoff="2026-09-17")
    config.update(
        release_inputs_root=str(root),
        release_inputs_manifest_sha256=pin,
        requested_as_of="2026-09-17",
    )
    run = driver.Run(config, {"paths": {}, "derive": {}, "stages": []})
    stage = {"id": "prep-spec", "release_inputs": ["ops/mvp2-release/inputs/x.json"]}
    with pytest.raises(driver.Refusal, match="prep-spec: .*lacks .*inputs/x.json"):
        driver.check_release_inputs(run, stage)
    driver.check_release_inputs(
        run, {"id": "ok", "release_inputs": [driver.BASELINE_INPUT]}
    )


def test_the_shipped_staging_stages_name_the_release_inputs_they_read() -> None:
    graph = json.loads(driver.GRAPH_DEFAULT.read_bytes())
    named = {s["id"]: s.get("release_inputs", []) for s in graph["stages"]}
    assert (
        "ops/mvp2-release/inputs/baseline/baseline-declared-inputs.json"
        in named["baseline-spec"]
    )
    assert "ops/mvp2-release/inputs/current-epoch-crosswalk.json" in named["prep-spec"]


def test_the_first_stage_writes_the_per_cycle_seeds_every_later_stage_reads() -> None:
    graph = {s["id"]: s for s in _shipped()["stages"]}
    seeds = graph["cycle-seeds"]
    assert "requires" not in seeds
    assert {Path(item).name for item in seeds["outputs"]} == {
        Path(name).name for name in CYCLE_SEEDS
    }
    assert graph["cycle-resolve"]["requires"] == ["cycle-seeds"]
    # the spec is derived from the cycle's own baseline, before the stages that read it
    assert graph["attribution-spec"]["requires"] == ["baseline"]
    assert "attribution-spec" in graph["selected-inputs"]["requires"]


def test_prep_spec_records_the_per_cycle_seeds_whose_pins_it_carries() -> None:
    # a seed that changes after prep-spec succeeded must refuse the kept prep-spec and
    # everything downstream: the consuming stage records the files, not only cycle-resolve
    stage = next(s for s in _shipped()["stages"] if s["id"] == "prep-spec")
    for name in (
        "attribution-spec.json",
        "in/implementation-reconciliation.json",
        "in/implementation-return-attribution.json",
    ):
        assert "{cycle}/" + name in stage["inputs"], name


def test_prep_spec_repins_the_staged_implementation_seeds_when_a_root_is_named(
    tmp_path: Path,
) -> None:
    # the prep spec carries the two implementation files of the predecessor; a cycle whose seeds were
    # staged (or rebuilt) has other bytes, so prep-spec re-pins them from the files the cycle holds
    graph = json.loads(SHIPPED.read_text(encoding="utf-8"))
    stage = next(s for s in graph["stages"] if s["id"] == "prep-spec")
    world_root = tmp_path / "world"
    cycle = world_root / "c"
    (cycle / "in").mkdir(parents=True)
    recon = cycle / "in" / "implementation-reconciliation.json"
    attr = cycle / "in" / "implementation-return-attribution.json"
    recon.write_bytes(b'{"r": 1}\n')
    attr.write_bytes(b'{"a": 2}\n')
    config = {
        "repo_root": "R",
        "python": "py",
        "cycle": cycle.as_posix(),
        "run": (cycle / "run").as_posix(),
        "code_commit": "c" * 40,
        "mode": "release",
        "requested_as_of": "2026-09-17",
        "ceremony": "full",
    }
    group = [
        item
        for item in stage["argv"]
        if isinstance(item, dict) and item.get("if") == "prep_pin_root_key"
    ]
    assert len(group) == 1
    # without the key the group adds nothing: the default command line is unchanged
    assert (
        driver.stage_argv(driver.Run(config, graph, offline=True), stage, group) == []
    )

    config["prep_pin_root_key"] = "world"
    config["prep_pin_root"] = world_root.as_posix()
    argv = driver.stage_argv(driver.Run(config, graph, offline=False), stage, group)
    pins = [argv[i + 1] for i, token in enumerate(argv) if token == "--pin"]
    sha = hashlib.sha256
    assert pins == [
        f"implementation_reconciliation=world:c/in/implementation-reconciliation.json@{sha(recon.read_bytes()).hexdigest()}",
        f"implementation_return_attribution=world:c/in/implementation-return-attribution.json@{sha(attr.read_bytes()).hexdigest()}",
    ]


IMPLEMENTATION_STAGES = (
    "implementation-reconciliation",
    "implementation-return-attribution",
)


def test_the_implementation_stages_take_no_desktop_workbook() -> None:
    # the workbook is on permanent hold (AGENTS.md): a release-inputs set without one must be complete, so
    # neither stage lists it among its release inputs or hands it to its builder
    graph = json.loads(SHIPPED.read_text(encoding="utf-8"))
    stages = {s["id"]: s for s in graph["stages"]}
    assert not [key for key in graph["paths"] if "workbook" in key]
    for stage_id in IMPLEMENTATION_STAGES:
        stage = stages[stage_id]
        assert not [i for i in stage["release_inputs"] if "workbook" in i], stage_id
        assert "--tt-workbook" not in stage["argv"], stage_id
        assert not [a for a in stage["argv"] if "workbook" in str(a)], stage_id


def test_the_implementation_stages_record_the_provider_generations_they_read() -> None:
    # a P123 or IBKR generation directory or the Schwab catalog changed in place after the stage ran
    # must fail the resume check: they are inputs of the stage, as the arguments that name them are
    graph = json.loads(SHIPPED.read_text(encoding="utf-8"))
    stages = {s["id"]: s for s in graph["stages"]}
    for stage_id in IMPLEMENTATION_STAGES:
        stage = stages[stage_id]
        for placeholder, flag in (
            ("{p123_generation}", "--p123-generation-root"),
            ("{ibkr_generation}", "--ibkr-generation-root"),
            ("{schwab_catalog}", "--schwab-catalog"),
        ):
            assert stage["argv"][stage["argv"].index(flag) + 1] == placeholder
            assert placeholder in stage["inputs"], (stage_id, placeholder)


def test_prep_spec_pins_the_model_book_export_from_the_release_inputs_root(
    tmp_path: Path,
) -> None:
    # the model book export decides whether the attended run builds the sleeve-basis contract (without
    # it the published implementation row stays on the account basis, N66), so it must not depend on a
    # hand-set run-configuration key: the release inputs hold it
    graph = json.loads(SHIPPED.read_text(encoding="utf-8"))
    stage = next(s for s in graph["stages"] if s["id"] == "prep-spec")
    inputs = tmp_path / "ri"
    impl = inputs / "ops" / "mvp2-release" / "inputs" / "implementation"
    impl.mkdir(parents=True)
    group = [
        item
        for item in stage["argv"]
        if isinstance(item, dict)
        and item.get("unless") == "implementation_model_book_perf"
    ]
    assert len(group) == 1
    config = {
        "repo_root": "R",
        "python": "py",
        "cycle": "C",
        "run": "C/run",
        "code_commit": "c" * 40,
        "mode": "release",
        "requested_as_of": "2026-09-17",
        "ceremony": "full",
    }

    def argv() -> list[str]:
        run = driver.Run(
            {k: v for k, v in config.items() if k != "release_inputs_root"},
            graph,
            offline=False,
        )
        if (
            "release_inputs_root" in config
        ):  # the manifest check is not what is tested here
            run.values["release_inputs_root"] = config["release_inputs_root"]
        return driver.stage_argv(run, stage, group)

    assert argv() == []  # no release inputs: the default command line is unchanged
    config["release_inputs_root"] = inputs.as_posix()
    assert argv() == []  # a root without the export: nothing to pin
    perf = impl / "model-book-perf.csv"
    perf.write_bytes(b"date,value\n")
    sha = hashlib.sha256(perf.read_bytes()).hexdigest()
    assert argv() == [
        "--pin",
        "implementation_model_book_perf=release_inputs:"
        f"ops/mvp2-release/inputs/implementation/model-book-perf.csv@{sha}",
    ]
    config["implementation_model_book_perf"] = "world:x@" + "0" * 64
    assert argv() == []  # an explicit pin wins; the group never doubles it


def test_the_validating_stages_pass_the_basis_inputs_the_attended_run_used() -> None:
    # the findings the ceremony and the lanes gate on must be the attended run's: without the
    # declaration, facts, ledger, ibkr root and tag map a sleeve row has nothing to be checked against.
    # One optional group, present only when the run names a release-inputs root, so a run without
    # one keeps the repository-default command lines byte for byte.
    graph = json.loads(SHIPPED.read_text(encoding="utf-8"))
    paths, derive = graph["paths"], graph["derive"]
    assert paths["release_inputs_strategy_basis"].endswith(
        "/sleeves/strategy-basis-declaration.json"
    )
    assert paths["release_inputs_tag_map"].endswith(
        "/sleeves/nested-strategy-tag-map.json"
    )
    assert paths["sleeve_facts"].endswith("/input/sleeve-account-facts.json")
    assert derive["ibkr_root"]["json_field"][1] == "sleeve_facts.ibkr_generation_root"
    expected = {
        "--strategy-basis": "{release_inputs_strategy_basis}",
        "--sleeve-facts": "{sleeve_facts}",
        "--provider-ledger": "{ledger_catalog}",
        "--ibkr-root": "{ibkr_root}",
        "--tag-map": "{release_inputs_tag_map}",
    }
    stages = {s["id"]: s for s in graph["stages"]}
    for stage_id in ("findings-panel", "ceremony", "lane-replica", "lane-real"):
        groups = [
            item
            for item in stages[stage_id]["argv"]
            if isinstance(item, dict) and item.get("if") == "release_inputs_root"
        ]
        assert len(groups) == 1, stage_id
        args = groups[0]["args"]
        for flag, value in expected.items():
            assert args[args.index(flag) + 1] == value, (stage_id, flag)
        assert "release_inputs" not in stages[stage_id]


def test_the_basis_group_is_absent_without_a_release_inputs_root() -> None:
    graph = json.loads(SHIPPED.read_text(encoding="utf-8"))
    stage = next(s for s in graph["stages"] if s["id"] == "findings-panel")
    config = {
        "repo_root": "R",
        "python": "py",
        "cycle": "C",
        "run": "C/run",
        "code_commit": "c" * 40,
        "mode": "release",
        "requested_as_of": "2026-09-17",
        "ceremony": "full",
    }
    run = driver.Run(config, graph, offline=True)
    argv = driver.stage_argv(run, stage)
    assert "--strategy-basis" not in argv and "--tag-map" not in argv
    assert "--crosswalk" in argv


def test_the_ledger_spec_stage_argv_carries_the_f1_pins_only_when_configured() -> None:
    """F1: the ledger spec stage passes the event completeness declaration and the Quantbase position closes pin."""

    graph = json.loads(SHIPPED.read_text(encoding="utf-8"))
    stage = next(
        s
        for s in graph["stages"]
        if any(
            isinstance(a, str) and a.endswith("release_ledger_spec.py")
            for a in s.get("argv", [])
        )
    )
    config = {
        "repo_root": "R",
        "python": "py",
        "cycle": "C",
        "run": "C/run",
        "code_commit": "c" * 40,
        "mode": "release",
        "requested_as_of": "2026-11-06",
        "ceremony": "full",
        "predecessor_ledger_spec": "P/pred.json",
    }
    bare = driver.stage_argv(driver.Run(config, graph, offline=True), stage)
    assert "--event-completeness-declaration" not in bare
    assert "--quantbase-position-closes" not in bare
    assert "--quantbase-rollback" not in bare
    full = driver.stage_argv(
        driver.Run(
            {
                **config,
                "event_completeness_declaration": "D/declaration-v5.json",
                "quantbase_position_closes": "D/SHV-closes.csv",
                "quantbase_rollback": "D/rollback.json",
            },
            graph,
            offline=True,
        ),
        stage,
    )
    assert (
        full[full.index("--event-completeness-declaration") + 1]
        == "D/declaration-v5.json"
    )
    assert full[full.index("--quantbase-position-closes") + 1] == "D/SHV-closes.csv"
    assert full[full.index("--quantbase-rollback") + 1] == "D/rollback.json"
    # nothing else moves: the F1 keys only append their own flags
    assert full[: len(bare)] == bare


def test_a_config_key_no_stage_reads_does_not_rebind_it_but_a_referenced_one_does(
    pass26: Path,
) -> None:
    """#890: bind each stage to the configuration its closure references."""

    config = json.loads((pass26 / "pass26-run.json").read_text(encoding="utf-8"))
    graph = _shipped()
    first = graph["stages"][0]["id"]
    base = driver.Run(config, graph, offline=True)
    referenced = {
        name
        for name in driver._PLACEHOLDER.findall(json.dumps(base.stage(first)))
        if name in config
        and isinstance(config[name], (str, int))
        and name not in driver._ALWAYS_BOUND_CONFIG
    }
    unused = "payload_budget_note_for_test"
    assert unused not in config
    with_unused = driver.Run({**config, unused: "a"}, graph, offline=True)
    changed_unused = driver.Run({**config, unused: "b"}, graph, offline=True)
    assert with_unused.stage_binding(first) == changed_unused.stage_binding(first)
    # an identity key always rebinds, even though no template names it
    moved = driver.Run(
        {**config, "mode": "probe" if config["mode"] != "probe" else "release"},
        graph,
        offline=True,
    )
    assert moved.stage_binding(first) != base.stage_binding(first)
    # a key some stage template references rebinds the stages whose closure reads it
    for key in sorted(referenced):
        changed = driver.Run(
            {**config, key: str(config[key]) + "x"}, graph, offline=True
        )
        assert changed.stage_binding(first) != base.stage_binding(first), key
        break
    else:
        pytest.skip("the first stage references no scalar config key")


def test_the_ledger_spec_stage_passes_the_f2_schwab_pins_only_when_configured() -> None:
    graph = json.loads(SHIPPED.read_text(encoding="utf-8"))
    stage = next(
        s
        for s in graph["stages"]
        if any(
            isinstance(a, str) and a.endswith("release_ledger_spec.py")
            for a in s.get("argv", [])
        )
    )
    config = {
        "repo_root": "R",
        "python": "py",
        "cycle": "C",
        "run": "C/run",
        "code_commit": "c" * 40,
        "mode": "release",
        "requested_as_of": "2026-11-06",
        "ceremony": "full",
        "predecessor_ledger_spec": "P/pred.json",
    }
    bare = driver.stage_argv(driver.Run(config, graph, offline=True), stage)
    assert "--schwab-gross-exposure" not in bare
    assert "--schwab-margin-interest" not in bare
    full = driver.stage_argv(
        driver.Run(
            {
                **config,
                "schwab_gross_exposure": "D/gross.json",
                "schwab_margin_interest": "D/margin.json",
            },
            graph,
            offline=True,
        ),
        stage,
    )
    assert full[full.index("--schwab-gross-exposure") + 1] == "D/gross.json"
    assert full[full.index("--schwab-margin-interest") + 1] == "D/margin.json"


def _stamp(cycle: Path, tier: str = "PROVISIONAL", not_a_release: bool = True) -> str:
    cycle.mkdir(parents=True, exist_ok=True)
    (cycle / "resolved-cycle.json").write_bytes(b'{"cycle_manifest_sha256": "m1"}')
    raw = json.dumps(
        {
            "tier": tier,
            "not_a_release": not_a_release,
            "schema_version": "qe-provisional-refresh/1",
            "cycle_manifest_sha256": "m1",
        }
    ).encode("utf-8")
    (cycle / "PROVISIONAL.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def test_a_release_cycle_never_gets_render_reuse_even_when_exported(
    tmp_path: Path,
) -> None:
    env = {
        "QE_RENDER_REUSE": "provisional",
        "QE_RENDER_STATE_ROOT": "C:/somewhere",
        "QE_RENDER_RUN_TOKEN": "abc",
        "KEEP": "1",
    }
    driver.stage_render_env(env, tmp_path)  # no stamp: a release cycle
    assert env == {"KEEP": "1"}
    assert not (tmp_path / "render-cache").exists()
    for tier, flag in (("RELEASE", True), ("PROVISIONAL", False)):  # forged stamps
        _stamp(tmp_path, tier, flag)
        env = {"QE_RENDER_REUSE": "provisional"}
        driver.stage_render_env(env, tmp_path)
        assert env == {}
    (tmp_path / "PROVISIONAL.json").write_bytes(b"not json")
    env = {}
    driver.stage_render_env(env, tmp_path)
    assert env == {}
    source = Path(driver.__file__).read_text(encoding="utf-8")
    assert source.index("stage_render_env(env, run.cycle)") < source.index(
        'rc = _launch(run, stage["id"], record, argv, log, log, env)'
    )


def test_a_provisional_cycle_gets_a_cache_and_a_token_bound_to_its_stamp(
    tmp_path: Path,
) -> None:
    stamp_sha = _stamp(tmp_path)
    env = {"QE_RENDER_RUN_TOKEN": "x"}
    driver.stage_render_env(env, tmp_path)
    assert env["QE_RENDER_REUSE"] == "provisional"
    assert env["QE_RENDER_RUN_TOKEN"] == stamp_sha
    assert Path(env["QE_RENDER_STATE_ROOT"]) == tmp_path / "render-cache"
    assert (tmp_path / "render-cache").is_dir()
    assert render_reuse_authorized(env)
    # another cycle's token, a missing token and a changed stamp are all refused
    assert not render_reuse_authorized({**env, "QE_RENDER_RUN_TOKEN": "0" * 64})
    assert not render_reuse_authorized(
        {k: v for k, v in env.items() if k != "QE_RENDER_RUN_TOKEN"}
    )
    _stamp(tmp_path, "PROVISIONAL", True)
    (tmp_path / "PROVISIONAL.json").write_bytes(
        b'{"tier": "PROVISIONAL", "not_a_release": true, "x": 1}'
    )
    assert not render_reuse_authorized(env)
    assert render_reuse_authorized({})


def test_a_provisional_cycle_is_refused_by_commit_and_preflight_before_any_write(
    world: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import release_preflight as pf

    config = json.loads(world["config"].read_text(encoding="utf-8"))
    _stamp(world["cycle"])
    before = sorted(p.name for p in world["cycle"].iterdir())
    run = driver.Run(config, {"paths": {}, "derive": {}, "stages": []})
    stage = {"id": "commit", "commit_gate": {"spec": "unused"}}
    with pytest.raises(driver.Refusal, match="provisional refresh root"):
        driver.check_commit_gate(run, stage)
    monkeypatch.setattr(driver, "check_config_paths", lambda _run: None)
    with pytest.raises(driver.Refusal, match="provisional refresh root"):
        pf.row_config_paths(run, pf.Env.__new__(pf.Env))
    assert sorted(p.name for p in world["cycle"].iterdir()) == before
    # an unstamped cycle is not touched by the guard
    (world["cycle"] / "PROVISIONAL.json").unlink()
    driver.refuse_provisional_cycle(run)


def test_deleting_the_stamp_after_a_reuse_stage_does_not_open_the_commit_gate(
    world: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import release_preflight as pf
    from test_release_driver import CHAIN, _drive, _graph

    config = json.loads(world["config"].read_text(encoding="utf-8"))
    _stamp(world["cycle"])
    graph = _graph(world, [CHAIN[0]])
    assert _drive(world, graph) == 0  # the stage ran with the reuse env
    state = json.loads((world["cycle"] / driver.STATE_NAME).read_text(encoding="utf-8"))
    assert state["stages"]["one"]["render_reuse"] is True
    (world["cycle"] / "PROVISIONAL.json").unlink()  # the stamp is gone
    run = driver.Run(config, json.loads(graph.read_text(encoding="utf-8")))
    stage = {"id": "commit", "commit_gate": {"spec": "unused"}}
    with pytest.raises(driver.Refusal, match="provisional render reuse"):
        driver.check_commit_gate(run, stage)
    monkeypatch.setattr(driver, "check_config_paths", lambda _run: None)
    with pytest.raises(driver.Refusal, match="provisional render reuse"):
        pf.row_config_paths(run, pf.Env.__new__(pf.Env))
