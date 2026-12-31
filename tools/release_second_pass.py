"""Second pass of the release recipe, between ``prep-spec`` and the g1 gate (``cycle --through``).

The base decomposition bundle first carries the predecessor's interval authority and as-of date.  This cuts it
again from this cycle's own preparation plans (the preparation stopped at the plan stages), repoints the run
config and the preparation spec at the new bundle, and places the cycle's provider generations in the workspace
fact admission reads.  Both steps are create-only and safe to repeat.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

SUFFIX = "-p2"


def repoint(path: Path, old: Path, new: Path) -> None:
    """Rewrite ``old`` bundle paths in a JSON file to ``new`` and refresh the pins that name a moved file."""

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return value.replace(f"{old.as_posix()}/", f"{new.as_posix()}/")
        if isinstance(value, list):
            return [walk(item) for item in value]
        if not isinstance(value, dict):
            return value
        out = {key: walk(item) for key, item in value.items()}
        if out != value and "sha256" in out and isinstance(out.get("path"), str):
            data = Path(out["path"]).read_bytes()
            out["sha256"] = hashlib.sha256(data).hexdigest()
            if "size_bytes" in out:
                out["size_bytes"] = len(data)
        return out

    value = json.loads(path.read_text(encoding="utf-8-sig"))
    path.write_text(json.dumps(walk(value), indent=1, sort_keys=True), encoding="utf-8")


def rebuild_base(
    base_config: Mapping[str, Any], plan_roots: Mapping[str, Path]
) -> dict[str, Any]:
    """The first-pass base-current config, cutting each mode from this cycle's plan."""

    source = Path(base_config["predecessor_bundle"])
    modes = {
        mode: {
            **definition,
            "plan_dir": plan_roots[mode.upper()].as_posix(),
            "authority_template": (
                source / mode / "base-source/source/interval-authority.json"
            ).as_posix(),
        }
        for mode, definition in base_config["modes"].items()
    }
    return {**base_config, "modes": modes}


def applied(cycle: Path) -> Path:
    """Written once ``prep-spec`` has run again on the second-pass bundle."""

    return cycle / "second-pass-applied.json"


def second_pass(config_path: Path, cycle: Path) -> bool:
    """Repoint the run config at the second-pass bundle; True while ``prep-spec`` still has to run on it."""

    import base_bundle_builder
    import portfolio_attended_preparation as preparation

    run = json.loads(config_path.read_text(encoding="utf-8-sig"))
    old = Path(run["base_decomposition_spec"]).parents[2]
    if old.name.endswith(SUFFIX):
        return not applied(cycle).is_file()
    new = old.with_name(old.name + SUFFIX)
    built = new.with_name(new.name + "-config.json")
    if not (new / "BUNDLE.json").is_file():
        planpass = cycle.parent / f"planpass-{cycle.name}"
        result = preparation._prepare_attended_inputs(  # noqa: SLF001
            preparation_spec_path=cycle / "in/spec.json",
            output_root=planpass,
            requested_as_of=run["requested_as_of"],
            evaluated_on=run["evaluated_on"],
            release_commit=run["code_commit"],
            resume=(planpass / "preparation-input-identity.json").is_file(),
            through_plans=True,
        )
        first = json.loads(
            old.with_name(old.name + "-config.json").read_text(encoding="utf-8-sig")
        )
        roots = {k: Path(v) for k, v in result["plan_roots"].items()}
        built.write_text(
            json.dumps(rebuild_base(first, roots), indent=1), encoding="utf-8"
        )
        if base_bundle_builder.main(["--config", str(built), "--out", str(new)]):
            raise RuntimeError(f"base-current second pass failed: {built}")
    spec = Path(run["predecessor_prep_spec"])
    repoint(spec, old, new)
    repoint(config_path, old, new)
    run = json.loads(config_path.read_text(encoding="utf-8-sig"))
    run["predecessor_prep_spec_sha256"] = hashlib.sha256(spec.read_bytes()).hexdigest()
    config_path.write_text(json.dumps(run, indent=1, sort_keys=True), encoding="utf-8")
    return True


def place(cycle: Path, coordination_root: Path) -> None:
    """Put the generations this cycle resolved where the full ceremony's fact admission reads them."""

    import release_world

    resolved = json.loads((cycle / "resolved-cycle.json").read_bytes())
    states = release_world.place_generations(
        resolved["providers"], coordination_root.parents[1], apply=True
    )
    print(f"provider generations: {states}", flush=True)
