"""Run a cycle recipe: every release input that is not a download is a step of it.

``python tools/release_cycle_recipe.py --config <cycle.json> --cutoff D [--phase P] [--only ID ...]``

The config names this cycle's folders, the previous run config and the owner's declarations; the
recipe (``contracts/release-cycle-recipe-v1.json``) names the steps.  A step is a repository command
(``tool`` + ``args``) or a small file operation (``render``, ``edit``, ``copy``, ``mechanical``).
Strings may use ``{cutoff}``, ``{world}``, ``{out}`` and any other config key, and
``{one:glob}`` (the only match), ``{id:glob}`` (its name), ``{newest:glob}`` (the last by name,
for timestamped capture folders), ``{sha:path}``, ``{size:path}``, ``{ref:glob}``
(``world:relative@sha256``), ``{dir:path}``, ``{json:path::a/b}`` and ``{selected:key}`` (a
selected file of the previous run).  ``one``, ``id``, ``sha`` and ``ref`` refuse a glob that
matches none or several files.  A command step that succeeded before and whose outputs all exist is skipped.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import csv
import datetime as dt
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any
import zipfile

import release_archive
import release_rehearsal

REPO = Path(__file__).resolve().parents[1]
RECIPE = REPO / "contracts" / "release-cycle-recipe-v1.json"
_PLACEHOLDER = re.compile(r"\{([a-z_0-9]+)(?::([^{}]*))?\}")


class RecipeError(ValueError):
    pass


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def previous_defaults(
    run: Mapping[str, Any], values: Mapping[str, str]
) -> dict[str, str]:
    """Where the previous cycle's run config says its own inputs are."""

    found: dict[str, str] = {}
    world = values["previous_world"]

    def put(key: str, value: object) -> None:
        if isinstance(value, str) and value:
            found[key] = value.replace("\\", "/")

    put("data_root", run.get("source_workspace"))
    put("mode", run.get("mode"))
    put("replica_workspace", run.get("replica_workspace"))
    put("previous_release_inputs", run.get("release_inputs_root"))
    put("previous_provenance_spec", run.get("provenance_spec"))
    spec = str(run.get("base_decomposition_spec", ""))
    if spec:  # <bundle>/spec/<mode>/base-decomposition-spec.json
        put("previous_base_bundle", Path(spec).parents[2].as_posix())
    bridges = str(run.get("model_vs_actual_input", ""))
    if bridges:
        path = Path(bridges.removeprefix("world:").split("@")[0])
        path = path if path.is_absolute() else Path(world) / path
        put("previous_mva_bridges", path.as_posix())
        put(
            "previous_mva_spec",
            path.with_name(
                path.name.replace("audit-bridges", "derive-spec")
            ).as_posix(),
        )
    day = values["previous_tag"]
    put(
        "reference_targets",
        f"{world}/l0/E{day[4:]}/targets-E{day}.csv",
    )
    put(
        "previous_returns",
        f"{world}/dataPortfolio/source-runs/f2-attribution-returns-{day}/attribution-returns.csv",
    )
    put("previous_capture_pins", run.get("capture_pins"))
    return found


# typed once, then the same until the owner changes them: each cycle records what it used
CARRIED = (
    "robuxio_account",
    "robuxio_usd_in",
    "grizzly_capture",
    "tt_workbook_sha256",
    "baseline_declarations",
    "security_aliases",
    "provenance_certification",
    "reference_targets",
)
SETTINGS = "cycle-settings.json"


def carried_settings(previous_world: str) -> dict[str, str]:
    path = Path(previous_world) / SETTINGS
    if not path.is_file():
        return {}
    return {k: v for k, v in json.loads(path.read_bytes()).items() if k in CARRIED}


def record_settings(values: Mapping[str, str]) -> None:
    path = Path(values["world"]) / SETTINGS
    path.parent.mkdir(parents=True, exist_ok=True)
    found = {k: values[k] for k in CARRIED if values.get(k)}
    path.write_text(json.dumps(found, indent=1, sort_keys=True), encoding="utf-8")


def following_settings(values: Mapping[str, str], before: str) -> dict[str, str]:
    """Settings that are the previous cycle's value moved on one step."""

    day = dt.date.fromisoformat(before) + dt.timedelta(days=1)
    while day.weekday() > 4:
        day += dt.timedelta(days=1)
    found = {
        "mva_start": day.isoformat(),
        "owner_instruction": f"refresh through {values['cutoff']}",
    }
    bridges = re.search(
        r"audit-bridges-([A-Y])\.json$", values.get("previous_mva_bridges", "")
    )
    if bridges:
        found["mva_tag"] = chr(ord(bridges[1]) + 1)
    spec = Path(expand(values.get("previous_mva_spec", ""), values))
    if spec.is_file():
        for strategy in json.loads(spec.read_bytes())["recipe"]["strategies"]:
            for op in strategy["ops"]:
                key = {"eu_port": "eu_epoch", "aif_port": "aif_epoch"}.get(
                    op.get("input", "")
                )
                epoch = str(op.get("epoch_path", ""))
                if epoch.startswith("cutoff_epoch_"):
                    key = "qsi_epoch"
                if key and (number := re.search(r"\d+$", epoch)):
                    found[key] = f"{epoch[: number.start()]}{int(number[0]) + 1}"
    return found


def _newest_statement(runs: Path) -> str:
    """The capture run for the latest day, as ``source-runs/...`` inside data-ibkr."""

    from quant_engine.ibkr import run_day

    found = sorted((run_day(p), p.name) for p in runs.iterdir() if p.is_dir())
    if not found:
        raise RecipeError(f"no capture runs in {runs}")
    return f"source-runs/{runs.name}/{found[-1][1]}/statement.xml"


def _har_root(values: Mapping[str, str]) -> str:
    """The retained HARs hold session headers: read them where they are, never copy."""

    before = values.get("previous_world", values["world"])
    carried = Path(expand(before, values)) / "p123-inputs"
    note = carried / "har-root.txt"
    if note.is_file():
        return note.read_text(encoding="utf-8").strip()
    return (carried / "har-root").as_posix()


def context(config: Mapping[str, Any], cutoff: str) -> dict[str, str]:
    """Names a step may use: the dates that follow from the cutoff, then the config."""

    day = dt.date.fromisoformat(cutoff)
    values = {
        "cutoff": cutoff,
        "tag": day.strftime("%Y%m%d"),
        "mmdd": day.strftime("%m%d"),
        "next_day": (day + dt.timedelta(days=1)).isoformat(),
        "today": dt.date.today().isoformat(),
        "repo": REPO.as_posix(),
    }
    for key, value in config.items():
        if isinstance(value, str):
            values[key] = value
    values.setdefault("out", values.get("world", ""))
    root = values.get("rehearsal_root")
    if root:  # the run config of a rehearsal points every write inside its folder
        values.setdefault("mirror", f"{root}/mirror/dataPortfolio")
    values["releases_dir"] = (
        f"{root}/evidence"
        if root
        else f"{values.get('data_root', '.')}/evidence/releases"
    )
    previous = values.get("previous_run")
    archives = Path(values.get("data_root", ".")) / "evidence/release-archives"
    if not previous and (archives / release_archive.LATEST).is_file():
        previous = values["previous_run"] = release_archive.predecessor_run(
            archives,
            values.get("predecessor_archive"),
            # a rehearsal writes only under its own folder, so it cannot restore
            restore_into=None
            if values.get("rehearsal_root")
            else Path(values["data_root"]),
        )
    if previous:
        run = json.loads(Path(expand(previous, values)).read_bytes())
        manifest = Path(run["cycle_manifest"])
        before = json.loads(manifest.read_bytes())["cutoff"]
        values.setdefault("previous_world", manifest.parent.as_posix())
        values.setdefault("previous_cycle", Path(run["cycle"]).as_posix())
        values.setdefault("previous_cutoff", before)
        values.setdefault("previous_tag", before.replace("-", ""))
        values.setdefault("previous_mmdd", before.replace("-", "")[4:])
        for key, value in previous_defaults(run, values).items():
            values.setdefault(key, value)
        for key, value in carried_settings(values["previous_world"]).items():
            values.setdefault(key, value)
        for key, value in following_settings(values, before).items():
            values.setdefault(key, value)
        # follow from the previous cycle and the cutoff; the config overrides any of them
        values.setdefault("qsi_previous_end", before)
        values.setdefault(
            "matrixport_previous_spec",
            f"{values['previous_world']}/dataMatrixport/mx-spec-{values['previous_mmdd']}.json",
        )
    values.setdefault("tt_min_capture_date", values["next_day"])
    if not values.get("calendar_authority"):  # none handed in: the drive authors it
        values["calendar_author"] = (
            f"{values['out']}/in/calendar-authority-{values['mmdd']}.json"
        )
    if (
        "world" in values
    ):  # the planning pass: its ledger and baseline feed the later steps
        values.setdefault("plan", f"{values['world']}/plan")
    if "world" in values:
        values.setdefault("har_root", _har_root(values))
        # absent, the statement-reserves step was skipped and the run config named a missing file
        values.setdefault(
            "statement_stage_root", f"{Path(values['world']).parent.as_posix()}/stage"
        )
    values.setdefault("python", Path(sys.executable).as_posix())
    # identities, dates and wording that no upstream file carries
    values.setdefault("declarations", f"{values.get('data_root', '.')}/declarations")
    values.setdefault("repo_root", REPO.as_posix())
    values.setdefault(
        "evidence_root", f"{Path(values.get('world', '.')).parent.as_posix()}/ev"
    )
    if values.get("captures"):  # where the capture step leaves each provider's files
        cap, ev = values["captures"], values.get("evidence_root", "")
        for key, value in {
            "previous_ibkr_spec": f"{values.get('previous_world')}/in/ibkr-spec-{values.get('previous_tag')}.json",
            "quantbase_conversion": f"{{one:{cap}/quantbase/*}}",
            "previous_p123_root": f"{values.get('data_root')}/dataPortfolio123",
            "p123_capture": f"{cap}/p123/capture",
            "p123_identity": f"{cap}/p123/identity",
            "fiat_chart": f"{{newest:{ev}/governed_price_eurusd/*/raw-a-EURUSD=X.json}}",
        }.items():
            values.setdefault(key, value)
        if not values.get("ibkr_current_statement"):  # the newest day of this capture
            runs = f"{cap}/dataIBKR/source-runs/refresh-{values['mmdd']}"
            values["ibkr_current_statement"] = _newest_statement(Path(runs))
    values.setdefault("evaluated_on", values["today"])
    values.setdefault("refresh_started_at", f"{values['evaluated_on']}T00:00:00Z")
    if values.get("evidence_root"):
        reports = sorted(glob.glob(f"{values['evidence_root']}/robuxio_track_record/*"))
        if reports and (stamp := re.match(r"\d{8}", Path(reports[-1]).name)):
            values.setdefault("robuxio_report_day", stamp[0])
    values.setdefault("release_inputs_name", f"ri{values['mmdd']}")
    values.setdefault("cycle", "cycle")
    if "repo_root" in values:
        for name, rev in (("commit", "HEAD"), ("tree", "HEAD^{tree}")):
            done = subprocess.run(
                ["git", "-C", expand(values["repo_root"], values), "rev-parse", rev],
                capture_output=True,
                text=True,
            )
            if done.returncode == 0:
                values.setdefault(name, done.stdout.strip())
    return values


def expand(text: str, values: Mapping[str, str]) -> str:
    def one(pattern: str) -> Path:
        found = sorted(glob.glob(pattern, recursive=True))
        if len(found) != 1:
            raise RecipeError(f"{len(found)} files match {pattern}")
        return Path(found[0])

    def placeholder(m: re.Match[str]) -> str:
        name, arg = m[1], m[2]
        if arg is None:
            if name not in values:
                raise RecipeError(f"the config has no {name!r}")
            return values[name]
        if name == "newest":
            found = sorted(glob.glob(arg, recursive=True))
            if not found:
                raise RecipeError(f"no file matches {arg}")
            return Path(found[-1]).as_posix()
        if name == "dir":
            return Path(arg).parent.as_posix()
        if name == "json":
            path, _, keys = arg.partition("::")
            node: Any = json.loads(one(path).read_text(encoding="utf-8-sig"))
            for key in keys.split("/"):
                node = node[int(key)] if isinstance(node, list) else node[key]
            return str(node).replace("\\", "/")
        if name == "selected":
            run = json.loads(Path(values["previous_run"]).read_bytes())
            relative = run["selected_files"][arg].removeprefix("world:").split("@")[0]
            return f"{values['previous_world']}/{relative}"
        if name == "one":
            return one(arg).as_posix()
        if name == "id":
            return one(arg).name
        if name == "sha":
            return _sha(one(arg))
        if name == "size":
            return str(one(arg).stat().st_size)
        if name == "ref":
            path = one(arg)
            relative = path.relative_to(Path(values["world"])).as_posix()
            return f"world:{relative}@{_sha(path)}"
        raise RecipeError(f"unknown placeholder {name}:{arg}")

    for _ in range(8):  # innermost first: {sha:{one:...}}
        text, count = _PLACEHOLDER.subn(placeholder, text)
        if not count:
            return text
    raise RecipeError(f"placeholders do not settle: {text}")


def render(value: Any, values: Mapping[str, str]) -> Any:
    """A JSON template with its strings expanded; ``{"$int": s}`` gives a number."""

    if isinstance(value, str):
        return expand(value, values)
    if isinstance(value, list):
        return [render(v, values) for v in value]
    if isinstance(value, dict):
        if set(value) == {"$names"}:  # the matching file names, sorted
            return sorted(
                Path(p).name for p in glob.glob(expand(value["$names"], values))
            )
        if set(value) == {"$header"}:  # a CSV's value columns: every one but "date"
            path = Path(expand(value["$header"], values))
            with path.open(encoding="utf-8", newline="") as handle:
                return [c for c in next(csv.reader(handle)) if c != "date"]
        if set(value) == {"$int"}:
            return int(expand(value["$int"], values))
        if set(value) == {"$json"}:  # a file, or [file, key] for one of its values
            spec = value["$json"]
            source, keys = (spec, []) if isinstance(spec, str) else (spec[0], spec[1:])
            found = json.loads(
                Path(expand(source, values)).read_text(encoding="utf-8-sig")
            )
            for key in keys:
                found = found[key]
            return found
        return {expand(k, values): render(v, values) for k, v in value.items()}
    return value


def _find(node: Any, key: Any) -> Any:
    if isinstance(key, dict):  # the one list item with these fields
        found = [x for x in node if all(x.get(k) == v for k, v in key.items())]
        if len(found) != 1:
            raise RecipeError(f"{len(found)} items match {key}")
        return found[0]
    return node[key]


def edit(
    document: Any, ops: Sequence[Mapping[str, Any]], values: Mapping[str, str]
) -> Any:
    """``{"at": [path], "set"|"delete"|"append"|"replace": ...}`` in order."""

    for op in ops:
        if not all(values.get(k) for k in op.get("when", ())):
            continue
        node = document
        for key in op["at"][:-1]:
            node = _find(node, key)
        key = op["at"][-1]
        if "delete" in op:
            node.pop(key, None)
        elif "set" in op:
            node[key] = render(op["set"], values)
        elif "append" in op:
            node[key] = _find(node, key) + render(op["append"], values)
        elif "replace" in op:
            old, new = (expand(x, values) for x in op["replace"])
            text = _find(node, key)
            if len(re.findall(old, text)) != 1:
                raise RecipeError(f"{old!r} is not once in {op['at']}")
            node[key] = re.sub(old, lambda _m: new, text)
        else:
            raise RecipeError(f"unknown edit: {op}")
    return document


def write_once(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() != data:
        raise RecipeError(f"{path} exists with other content")
    path.write_bytes(data)


def dumps(value: Any, step: Mapping[str, Any]) -> bytes:
    text = json.dumps(
        value,
        indent=step.get("indent", 1),
        sort_keys=step.get("sort_keys", False),
        ensure_ascii=step.get("ensure_ascii", True),
        separators=(",", ":") if step.get("indent", 1) is None else None,
    )
    return (text + ("\n" if step.get("newline") else "")).encode()


def step_render(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    value = render(step["value"], values)
    write_once(Path(expand(step["to"], values)), dumps(value, step))


def step_edit(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    text = Path(expand(step["from"], values)).read_text(encoding="utf-8-sig")
    for old, new in step.get("text", ()):  # path moves before parsing
        text = text.replace(expand(old, values), expand(new, values))
    value = edit(json.loads(text), step.get("ops", ()), values)
    write_once(Path(expand(step["to"], values)), dumps(value, step))


def step_copy(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    for source, target in step["files"]:
        source, _, member = source.partition("!")  # archive!name: one zip member
        path = Path(expand(source, values))
        if member:
            with zipfile.ZipFile(path) as archive:
                found = [n for n in archive.namelist() if Path(n).name == member]
                if len(found) != 1:
                    raise RecipeError(f"{len(found)} members {member} in {path}")
                data = archive.read(found[0])
        else:
            data = path.read_bytes()
        write_once(Path(expand(target, values)), data)


def step_mechanical(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    import release_prepare_cycle

    argv = [f"--{k}={expand(v, values)}" for k, v in step["args"].items()]
    for name, value in step.get("optional", {}).items():
        try:
            argv.append(f"--{name}={expand(value, values)}")
        except RecipeError as exc:
            print(f"WARNING: {step['id']} runs without --{name}: {exc}")
    release_prepare_cycle.build(release_prepare_cycle.parser().parse_args(argv))


def step_folders(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    for path in step["paths"]:
        Path(expand(path, values)).mkdir(parents=True, exist_ok=True)


BUILTINS: dict[str, Callable[[Mapping[str, Any], Mapping[str, str]], None]] = {
    "render": step_render,
    "edit": step_edit,
    "copy": step_copy,
    "folders": step_folders,
    "mechanical": step_mechanical,
}


def run_step(step: Mapping[str, Any], values: Mapping[str, str]) -> str:
    if "when" in step and not all(values.get(k) for k in step["when"]):
        return "not configured"
    outputs = [expand(o, values) for o in step.get("outputs", ())]
    root = values.get("rehearsal_root")
    if (
        root
        and outputs
        and not any(release_rehearsal.inside(o, root) for o in outputs)
        and all(glob.glob(o) for o in outputs)
    ):
        return "kept"  # already in a live folder, which a rehearsal only reads
    # kept only after a success: a tool that failed may leave outputs behind
    done_mark = Path(values.get("out", "")) / ".recipe-done" / step["id"]
    if outputs and done_mark.is_file() and all(glob.glob(o) for o in outputs):
        return "kept"
    if "builtin" in step:
        from release_cycle_builders import BUILDERS

        {**BUILTINS, **BUILDERS}[step["builtin"]](step, values)
        if outputs:  # a create-only builder must not run again on resume
            done_mark.parent.mkdir(parents=True, exist_ok=True)
            done_mark.write_text("ok", encoding="utf-8")
        return "written"
    args = [expand(a, values) for a in step["args"]]
    given = {Path(a).as_posix() for a in args}
    for output in outputs:  # some tools do not make their output folder
        folder = Path(output).parent
        if "*" not in folder.as_posix():
            # a tool handed the folder itself makes it, and may refuse one that exists
            made = folder.parent if folder.as_posix() in given else folder
            made.mkdir(parents=True, exist_ok=True)
    done = subprocess.run([sys.executable, str(REPO / step["tool"]), *args])
    if done.returncode:
        raise RecipeError(f"{step['id']}: {step['tool']} exit {done.returncode}")
    missing = [o for o in outputs if not glob.glob(o)]
    if missing:
        raise RecipeError(f"{step['id']} did not write {missing}")
    done_mark.parent.mkdir(parents=True, exist_ok=True)
    done_mark.write_text("ok", encoding="utf-8")
    return "ran"


def steps(recipe: Path, phase: str | None, only: Sequence[str]) -> list[dict[str, Any]]:
    found = json.loads(recipe.read_bytes())["steps"]
    unknown = set(only) - {s["id"] for s in found}
    if unknown:
        raise RecipeError(f"no step {sorted(unknown)}")
    return [
        s
        for s in found
        if (not only or s["id"] in only) and (phase is None or s["phase"] == phase)
    ]


def require_frozen_code(repo: Path) -> None:
    """A release is built from merged, unchanged code: ``attest`` refuses anything else at the end."""

    def git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, text=True
        )

    if git("rev-parse", "--git-dir").returncode:
        raise RecipeError(f"{repo} is not a git checkout")
    if git("status", "--porcelain", "--untracked-files=no").stdout.strip():
        raise RecipeError(f"{repo} has uncommitted changes: commit and merge first")
    if git("merge-base", "--is-ancestor", "HEAD", "origin/main").returncode:
        raise RecipeError(f"{repo} HEAD is not on origin/main: merge first (git fetch)")


def run(
    config_path: Path,
    cutoff: str,
    *,
    phase: str | None = None,
    only: Sequence[str] = (),
    recipe: Path = RECIPE,
) -> Path | None:
    """Run the steps; the run config they write, if the config names one."""

    sources = [REPO, REPO / "tools", *sorted(REPO.glob("packages/*/src"))]
    os.environ["PYTHONPATH"] = os.pathsep.join(str(p) for p in sources)
    os.environ["PYTHONUTF8"] = "1"
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    values = context(config, cutoff)
    if root := values.get("rehearsal_root"):
        for key in ("world", "out", "replica_workspace", "statement_stage_root"):
            if values.get(key) and not release_rehearsal.inside(values[key], root):
                raise RecipeError(f"rehearsal: {key}={values[key]} is outside {root}")
        release_rehearsal.enforce(root)
    else:
        require_frozen_code(Path(expand(values["repo_root"], values)))
    if values.get("world"):
        record_settings(values)
    for step in steps(recipe, phase, only):
        print(f"recipe {step['id']}: {run_step(step, values)}", flush=True)
    return (
        Path(expand(values["run_config"], values)) if "run_config" in values else None
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--phase")
    parser.add_argument("--only", nargs="+", default=[])
    parser.add_argument("--recipe", type=Path, default=RECIPE)
    a = parser.parse_args(argv)
    try:
        run(a.config, a.cutoff, phase=a.phase, only=a.only, recipe=a.recipe)
    except (OSError, ValueError, KeyError) as exc:
        print(f"release-cycle-recipe: FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
