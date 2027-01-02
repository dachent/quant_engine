"""The cycle recipe steps that need code: statement specs, attribution returns spec, release inputs,
finality records.  Every id, root and judgement comes from the recipe step and the cycle config."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import contextlib
import csv
from datetime import date, timedelta
import glob
import hashlib
import io
import json
import re
from pathlib import Path
import subprocess
import sys
from typing import Any

from release_cycle_recipe import REPO, RecipeError, dumps, expand, render, write_once

INPUTS = "ops/mvp2-release/inputs/"


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _canonical(value: Any) -> bytes:
    return (json.dumps(value, indent=2) + "\n").encode()


def statements(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """The previous statement spec with this cycle's balance page; other sources carried, hash-checked."""

    previous = Path(expand(step["previous"], values))
    out = Path(expand(step["out_dir"], values))
    day = values["cutoff"]
    for item in step["providers"]:
        spec = _json(previous / f"spec-{item['provider']}.json")
        for source in spec["sources"]:
            balance = source["role"] == "BALANCE_PAGE_TEXT"
            path = (
                Path(expand(item["balance_page"], values))
                if balance
                else previous / source["relative_path"]
            )
            data = path.read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            if balance:
                source.update(
                    as_of_date=day,
                    expected_sha256=digest,
                    expected_size_bytes=len(data),
                    statement_id=f"{item['prefix']}-balance-{day}",
                )
            if digest != source["expected_sha256"]:
                raise RecipeError(f"{path} is not the carried statement source")
            write_once(out / source["relative_path"], data)
        spec.update(
            as_of_date=day, roots={"statements": str(Path(values["world"]) / out.name)}
        )
        if "in_dir" in step:
            spec["roots"] = {"statements": str(Path(expand(step["in_dir"], values)))}
        target = out / f"spec-{item['provider']}.json"
        text = json.dumps(spec, indent=1)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")


def carry_tree(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """A folder carried unchanged from the previous cycle, session secrets left behind."""

    source = Path(expand(step["from"], values))
    target = Path(expand(step["to"], values))
    files = sorted(p for p in source.rglob("*") if p.is_file())
    if not files:
        raise RecipeError(f"nothing to carry in {source}")
    for path in files:
        if not any(path.match(pattern) for pattern in step["exclude"]):
            write_once(target / path.relative_to(source), path.read_bytes())


def carry_file(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """One retained file, brought under the world so the run reads only inside its roots."""

    write_once(
        Path(expand(step["to"], values)),
        Path(expand(step["from"], values)).read_bytes(),
    )


def statement_reserves(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """Stage each statement spec and list the generations the ledger reserves against."""

    out = Path(expand(step["out_dir"], values))
    stage_root = Path(expand(step["stage_root"], values))
    rows = []
    for item in step["providers"]:
        target = stage_root / item["root"]
        spec = out / f"spec-{item['provider']}.json"
        done = subprocess.run(
            [sys.executable, str(REPO / step["tool"]), "stage", str(spec), str(target)],
            capture_output=True,
            text=True,
        )
        if done.returncode:
            raise RecipeError(
                f"{item['provider']} statement stage: {done.stderr[-600:]}"
            )
        ident = json.loads(done.stdout)["generation_id"]
        generation = next((target / "generations" / ident).glob("*-generation.json"))
        rows.append(
            {
                "path": str(generation),
                "sha256": _sha(generation),
                "size_bytes": generation.stat().st_size,
                "role": item["role"],
            }
        )
    write_once(Path(expand(step["to"], values)), json.dumps(rows, indent=1).encode())


def attribution_spec(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """Carried account series, then every member rebuilt from this cycle's captures.

    A member replaces the previous series of the same name, or the one ``replaces`` lists first
    that the previous returns hold (a series renamed last cycle already carries its new name).
    """

    old = Path(expand(step["previous_returns"], values))
    with old.open(encoding="utf-8", newline="") as handle:
        have = {row["series_id"] for row in csv.DictReader(handle)}
    pin = {"path": old.as_posix(), "sha256": _sha(old)}
    carried = sorted(s for s in have if s.startswith(step["carry_prefix"]))
    members: list[dict[str, Any]] = [{"kind": "carry", **pin, "series_ids": carried}]
    for raw in step["members"]:
        member = render(raw, values)
        source = Path(member.pop("path"))
        names = [*member.pop("replaces", []), member["series_id"]]
        row = {
            "kind": member.pop("kind"),
            "path": source.as_posix(),
            "sha256": _sha(source),
            **member,
        }
        if step.get("replace_all", True):
            found = [n for n in names if n in have]
            if not found:
                raise RecipeError(f"the previous returns have none of {names}")
            row["replaces_from"] = {**pin, "series_id": found[0]}
            if "first_date" in row:  # keep the spec's key order
                row["first_date"] = row.pop("first_date")
        members.append(row)
    value = {
        "as_of_date": values["cutoff"],
        "method": render(step["method"], values),
        "members": members,
    }
    write_once(Path(expand(step["to"], values)), dumps(value, step))


def release_inputs_cycle(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """The previous release inputs plus this cycle's files (``release_inputs.py new-cutoff``)."""

    from quant_engine.core import (
        is_cutoff_dependent_release_input,
        link_or_copy,
        load_release_inputs,
    )
    import release_inputs

    old = Path(expand(step["previous"], values))
    manifest_file = old / "release-inputs.manifest.json"
    previous = load_release_inputs(old, _sha(manifest_file))  # hash-verified reads
    out = Path(expand(step["out"], values))
    stage = out.with_name(out.name + "-src")
    files: dict[str, Path] = {}

    def put(logical: str, data: bytes | Path) -> Path:
        path = stage / logical
        if isinstance(data, Path) and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            link_or_copy(data, path)
        else:
            write_once(path, data.read_bytes() if isinstance(data, Path) else data)
        files[logical] = path
        return path

    def src(text: str) -> Path:
        return Path(expand(text, values))

    provenance: list[dict[str, Any]] = []

    def implementation(name: str, path: Path, why: str) -> None:
        logical = INPUTS + "implementation/" + name
        target = put(logical, path)
        provenance.append(
            {
                "path": logical,
                "sha256": _sha(target),
                "size_bytes": target.stat().st_size,
                "source": why,
            }
        )

    for item in step["implementation"]:
        implementation(item["name"], src(item["source"]), render(item["why"], values))

    xml = step["activity_xml"]
    generation = src(xml["generation"])
    xml_folder = f"implementation/{xml['folder']}/"
    old_files = {
        previous.sha256(name): previous.path(name)
        for name in previous.paths
        if xml_folder in name and name.endswith(".xml")
    }
    new_files = {_sha(p): p for p in src(xml["runs"]).rglob("statement.xml")}
    current = src(xml["current"])
    current_sha = _sha(current)
    note = f"{xml['schema']} XML named by generation {generation.parent.name[:8]} (copied by sha256)"
    for artifact in _json(generation)["artifacts"]:
        if artifact["schema"]["name"] != xml["schema"]:
            continue
        digest = artifact["sha256"]
        path = old_files.get(digest) or new_files.get(digest)
        if path is None:
            raise RecipeError(f"no file holds {artifact['artifact_id']}")
        name = xml["prefix"] + artifact["artifact_id"].replace("/", "_").replace(
            "statement.xml", "stmt.xml"
        )
        relative = (
            f"{xml['folder']}/current-increment.xml"
            if digest == current_sha
            else f"{xml['folder']}/root/{name}"
        )
        implementation(relative, path, note)

    listing = {
        "schema": "builder-inputs-provenance/1",
        "cutoff": values["cutoff"],
        "note": render(step["note"], values),
        "files": sorted(provenance, key=lambda f: f["path"]),
    }
    put(
        INPUTS + "implementation/implementation-inputs-provenance.json",
        json.dumps(listing, indent=1).encode(),
    )
    for logical, source in step["files"].items():
        put(logical, src(source))

    # sleeve declarations: last cycle's documents with this capture's cutoff and source pins
    def carried(name: str) -> Path:
        return previous.path(INPUTS + "sleeves/" + name)

    csv_dir = src(step["account_csv_dir"])
    facts = _json(carried(step["account_facts"]))
    facts["data_cutoff"] = values["cutoff"]
    facts_file = put(INPUTS + "sleeves/" + step["account_facts"], _canonical(facts))

    text = carried("sleeve-declared-inputs.json").read_text(encoding="utf-8")
    for old_text, new_text in [
        [
            f'"last_day": "{values["previous_cutoff"]}"',
            f'"last_day": "{values["cutoff"]}"',
        ],
    ]:
        if text.count(old_text) != 1:
            raise RecipeError(f"{old_text} is not once in the sleeve declarations")
        text = text.replace(old_text, new_text)
    if values.get(
        "security_aliases"
    ):  # owner judgement: a provider security id re-issued
        aliases = json.dumps(_json(values["security_aliases"]))[1:-1]
        if text.count('"aliases": {') != 1:
            raise RecipeError("the sleeve declarations have no single aliases object")
        text = text.replace('"aliases": {', '"aliases": {' + aliases + ",", 1)
    declared = put(INPUTS + "sleeves/sleeve-declared-inputs.json", text.encode())

    policy = _json(carried("sleeve-policy-manifest.json"))

    def repin(entry: dict[str, Any], path: Path) -> None:
        entry["sha256"] = _sha(path)
        entry["size_bytes"] = path.stat().st_size

    fund = policy[step["account_policy"]]
    repin(fund["declared_inputs"], facts_file)
    sources = fund["sources"]
    for entry in [
        sources["account_activity"],
        sources["accounts"],
        *sources["dashboards"].values(),
    ]:
        entry["sha256"] = _sha(csv_dir / entry["file"])
    repin(policy["sleeve-account-facts"]["declared_inputs"], declared)
    put(INPUTS + "sleeves/sleeve-policy-manifest.json", _canonical(policy))

    entries = previous.paths
    args = [
        "new-cutoff",
        "--root", str(old),
        "--manifest-sha256", _sha(manifest_file),
        "--cutoff", values["cutoff"],
        "--out", str(out),
    ]  # fmt: skip
    for logical, path in files.items():
        args += ["--file", f"{logical}={path}"]
    for entry in entries:
        if xml_folder in entry and entry not in files:
            args += ["--drop", entry]
    for name in step["capture_proofs"]:
        proof = previous.path(
            f"{INPUTS}implementation/capture-proofs/{name}.proof.json"
        )
        args += ["--capture-proof", f"{INPUTS}implementation/{name}={proof}"]
    why = render(step["carry_reason"], values)
    for entry in entries:
        if entry in files or xml_folder in entry or "capture-proofs" in entry:
            continue
        if is_cutoff_dependent_release_input(entry):
            args += ["--carry-stale", f"{entry}={why}"]
    report = io.StringIO()
    with contextlib.redirect_stdout(report):
        code = release_inputs.main(args)
    if code:
        raise RecipeError(
            f"release_inputs new-cutoff exit {code}: {report.getvalue()[-800:]}"
        )


def finality(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """``qe-capture-finality/1`` records for this cycle's generations (owner of the writer:
    release_cycle_manifest)."""

    import release_cycle_manifest

    world = Path(values["out"])
    for item in step["records"]:
        root = world / expand(item["root"], values)
        generation = expand(item["generation"], values)
        evidence = expand(item["evidence"], values)
        record = release_cycle_manifest.finality_record_path(root, generation)
        if not record.exists():
            release_cycle_manifest.write_finality_record(
                root, item["provider"], generation, values["cutoff"], evidence
            )


def latest_generations(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """Each provider's generation for the cutoff, before any finality record exists: the planning
    pass needs the ids to write the records the cycle resolve then requires."""

    import release_cycle_manifest

    run = _json(Path(values["previous_run"]))
    declared = _json(Path(run["cycle_manifest"]))["providers"]
    roots = {"world": Path(values["out"]), "data": Path(values["data_root"])}
    found = {}
    for provider_id, provider in sorted(declared.items()):
        if provider["finality_source"] == release_cycle_manifest.GENERATION_MANIFEST:
            continue
        root = roots[provider["root"]["root_key"]] / provider["root"]["relative"]
        found[provider_id] = release_cycle_manifest.latest_generation_id(
            provider_id,
            provider,
            root / "generations",
            values["cutoff"],
            values["evaluated_on"],
        )
    write_once(Path(expand(step["to"], values)), json.dumps(found, indent=1).encode())


def factor_bundle(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """The public factor bundle from this cycle's French factor capture."""

    import portfolio_public_decomposition_sources as french

    feeds = Path(expand(step["feeds"], values))
    listed = _json(feeds)
    paths: dict[str, dict[str, Path]] = {"source": {}, "manifest": {}}
    for key in french.SOURCE_KEYS:
        for name, found in paths.items():
            row = listed["factor_feeds"][key][name]
            found[key] = feeds.parent / "raw" / row["path"]
            if hashlib.sha256(found[key].read_bytes()).hexdigest() != row["sha256"]:
                raise RecipeError(f"{found[key]} differs from {feeds.name}")
    run = listed["acquisition_run"]
    french.write_bundle(
        Path(expand(step["catalog"], values)),
        paths["source"],
        paths["manifest"],
        Path(expand(step["to"], values)),
        run["run_started_at_utc"],
        run["run_ended_at_utc"],
        run["evaluation_date"],
    )


def qsi_prices(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """One QSI price file from this cycle's per-ticker captures: the price extension both QSI steps read."""

    paths = sorted(glob.glob(expand(step["from"], values)))
    start = date.fromisoformat(values["cutoff"]) - timedelta(days=step["days"])
    payloads = [_json(p) for p in paths]
    if not payloads:
        raise RecipeError(f"no QSI price captures match {step['from']}")
    latest = {(r["Ticker"], r["Date"]): r for v in payloads for r in v["rows"]}
    rows = [latest[k] for k in sorted(latest) if k[1][:10] >= start.isoformat()]
    merged = {
        **{
            k: payloads[0][k]
            for k in ("schema_version", "provider", "transport", "dataset")
        },
        "interval": "1d",
        "columns": payloads[0]["columns"],
        "tickers": sorted({r["Ticker"] for r in rows}),
        "rows": rows,
    }
    write_once(Path(expand(step["to"], values)), json.dumps(merged).encode())


BUILDERS: dict[str, Callable[[Mapping[str, Any], Mapping[str, str]], None]] = {
    "qsi_prices": qsi_prices,
    "factor_bundle": factor_bundle,
    "carry_tree": carry_tree,
    "carry_file": carry_file,
    "statement_reserves": statement_reserves,
    "statements": statements,
    "attribution_spec": attribution_spec,
    "release_inputs": release_inputs_cycle,
    "finality": finality,
}


def attribution_template(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """Last cycle's attribution template bound to this cycle's returns and member versions."""

    template = _json(expand(step["template"], values))
    spec = _json(expand(step["returns_spec"], values))
    versions = {
        m["series_id"]: m["version_ref"] for m in spec["members"] if "series_id" in m
    }
    bound = template["return_source"]
    for key, value in render(step["return_source"], values).items():
        bound[key] = value
    template["as_of_date"] = values["cutoff"]
    for row in template["benchmark_assignments"]:
        if row["benchmark_id"]:
            row["version_ref"] = versions[row["benchmark_id"]]
    for row in template["comparisons"]:
        for rule in step["dispositions"].get(row["strategy_id"], ()):
            ident = versions[rule["series"]].split(":")[rule["part"]][:8]
            row["disposition"], count = re.subn(
                rf"{rule['label']} [0-9a-f]{{8}}",
                f"{rule['label']} {ident}",
                row["disposition"],
            )
            if count != 1:
                raise RecipeError(
                    f"{rule['label']!r} is not once in {row['strategy_id']}"
                )
    text = json.dumps(template, indent=2) + "\n"
    write_once(Path(expand(step["to"], values)), text.encode())


BUILDERS["attribution_template"] = attribution_template


def certify(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """The provenance probe dated at the cutoff, with the certification text of the owner's file
    ``{strategy_id: text}`` appended to each catalog row it names."""

    spec = _json(expand(step["from"], values))
    words = _json(expand(step["certification"], values))
    spec["as_of_date"] = values["cutoff"]
    spec["acquisition_date"] = values["evaluated_on"]
    catalog = spec["strategy_version_catalog"]
    catalog["as_of_date"] = values["cutoff"]
    done = set()
    for row in catalog["strategies"]:
        if row["strategy_id"] in words:
            row["compatibility_reason"] += words[row["strategy_id"]]
            done.add(row["strategy_id"])
    if done != set(words):
        raise RecipeError(f"no catalog row for {sorted(set(words) - done)}")
    text = json.dumps(spec, indent=1, sort_keys=True)
    write_once(Path(expand(step["to"], values)), text.encode())


BUILDERS["certify"] = certify


BUILDERS["latest_generations"] = latest_generations


from release_provider_steps import BUILDERS as PROVIDER_BUILDERS  # noqa: E402


BUILDERS.update(PROVIDER_BUILDERS)
