"""Recipe steps that rebuild this cycle's provider generations and FX rates.

Inputs are the previous cycle's world, this cycle's capture folder (``captures``: what the capture
step leaves, ``data<Provider>/source-runs/...``) and the owner's declarations.  Nothing is judged
here: a Portfolio123 identity FAIL stops the recipe; a new warning goes into the release warnings.
"""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from release_cycle_recipe import REPO, RecipeError, expand, write_once


def _json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _run(*argv: str) -> str:
    done = subprocess.run([sys.executable, *argv], capture_output=True, text=True)
    if done.returncode:
        raise RecipeError(
            f"{' '.join(argv[:3])}: {(done.stderr or done.stdout)[-900:]}"
        )
    return done.stdout


def _plan_and_stage(tool: str, root: Path, argv: list[str]) -> tuple[str, str]:
    """Run ``plan``, stage the one plan file it added; the plan path and generation id."""

    before = set(root.glob("cutovers/plans/*/plan.json"))
    _run(tool, *argv)
    added = set(root.glob("cutovers/plans/*/plan.json")) - before
    if len(added) != 1:
        raise RecipeError(f"{tool} added {len(added)} plans in {root}")
    plan = str(added.pop())
    staged = json.loads(_run(tool, "stage", plan).strip().splitlines()[-1])
    return plan, staged["generation_id"]


def _link_retained(source: str, target: str) -> None:
    """Hard-link a capture's source run (never rewritten); copy everything else."""

    if "source-runs" in Path(source).parts:
        if os.path.exists(target):
            return
        try:
            os.link(source, target)
            return
        except OSError:  # another volume
            pass
    shutil.copy2(source, target)


def _carry(source: Path, target: Path) -> None:
    if not source.is_dir():
        raise RecipeError(f"no folder {source}")
    shutil.copytree(source, target, dirs_exist_ok=True, copy_function=_link_retained)


def _moved(value: Any, old: str, new: str) -> Any:
    """``value`` with every path under ``old`` moved under ``new``."""

    if isinstance(value, dict):
        return {k: _moved(v, old, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_moved(v, old, new) for v in value]
    if isinstance(value, str) and (value == old or value.startswith(old + "\\")):
        return new + value[len(old) :]
    return value


def new_ibkr_runs(base: Mapping[str, Any], runs: Path) -> list[Path]:
    """Capture runs for days after the previous spec's last one (a re-fetch of an old day stays out)."""

    from quant_engine.ibkr import run_day

    last = max(str(s["as_of_date"]) for s in base["sources"])
    return [
        run
        for run in sorted(p for p in runs.iterdir() if p.is_dir())
        if run_day(run).isoformat() > last
    ]


def carry_closed_accounts(base: Mapping[str, Any], cutoff: str) -> None:
    """A gap ruled for a closed account (provenance cites IBKR's ``dateClosed``) and running to the
    previous spec's last day runs to the cutoff.  Every other gap stays and the builder refuses."""

    last = max(str(s["as_of_date"]) for s in base["sources"])
    for row in base.get("declared_general_exclusions", ()):
        if "dateClosed" in row["provenance"] and row["gap"].endswith(f" to {last}"):
            row["gap"] = row["gap"].removesuffix(last) + cutoff


def provider_ibkr(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    world = Path(values["world"])
    previous = Path(values["previous_world"])
    root = world / "dataIBKR"
    refresh = f"source-runs/refresh-{values['mmdd']}"
    _carry(previous / "dataIBKR" / "source-runs", root / "source-runs")
    _carry(Path(values["captures"]) / "dataIBKR" / refresh, root / refresh)
    base = _json(expand(step["previous_spec"], values))
    previous_world = Path(base["roots"]["data-ibkr"]).parent
    base = _moved(base, str(previous_world), str(world))
    pinned = "dataPortfolio/baseline"  # the pinned generation and its CURRENT pointer
    _carry(previous_world / pinned, world / pinned)
    base["roots"]["xbin"] = str(world / "xBin")
    held = Path(values["captures"]) / "xBin"  # the account report the spec pins
    _carry(held if held.is_dir() else previous / "xBin", world / "xBin")
    carry_closed_accounts(base, values["cutoff"])
    seed = world / "in" / f"ibkr-base-{values['tag']}.json"
    write_once(seed, (json.dumps(base, indent=1, sort_keys=True) + "\n").encode())
    spec = world / "in" / f"ibkr-spec-{values['tag']}.json"
    if not spec.exists():
        runs = new_ibkr_runs(base, root / refresh)
        argv = [
            "-m",
            "quant_engine.ibkr.capture",
            "bind-spec",
            "--base-spec",
            str(seed),
        ]
        argv += ["--root-id", "data-ibkr", "--as-of", values["cutoff"], "--flex-only"]
        argv += ["--preflight", "--out", str(spec)]
        for run in runs:
            argv += ["--run-dir", str(run)]
        _run(*argv)
    _run(str(REPO / "tools/ibkr_generation.py"), "stage", str(spec), str(root))


def provider_schwab(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """The capture composes the Schwab spec; here its roots move into this world and it is staged."""

    refresh = f"source-runs/refresh-{values['tag']}"
    captured = Path(values["captures"]) / "dataSchwab" / refresh
    root = Path(values["world"]) / "kept" / "dataSchwab"
    _carry(captured, root / refresh)
    found = sorted(captured.glob("ledger-schwab-generation-spec-*-retained.json"))
    if len(found) != 1:
        raise RecipeError(f"{len(found)} retained Schwab specs in {captured}")
    spec = _json(found[0])
    for key, value in spec["roots"].items():
        _, hit, tail = value.replace("\\", "/").partition(f"/{refresh}/")
        if hit:
            spec["roots"][key] = str(root / refresh / tail)
    target = Path(values["world"]) / "in" / f"schwab-spec-{values['tag']}.json"
    write_once(target, (json.dumps(spec, indent=1, sort_keys=True) + "\n").encode())
    _run(str(REPO / "tools/schwab_generation.py"), "stage", str(target), str(root))


def provider_quantbase(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """Plan and stage from the converter's output folder; its report carries the expected counts."""

    converted = Path(expand(step["conversion"], values))
    report = _json(converted / "conversion-report.json")
    if report["cutoff"] != values["cutoff"]:
        raise RecipeError(f"{converted} was converted for {report['cutoff']}")
    root = Path(values["world"]) / "dataQuantbase"
    previous = Path(values["previous_world"]) / "dataQuantbase"
    _carry(previous / "quarantine", root / "quarantine")
    quarantine = sorted(p.name for p in (root / "quarantine" / "plans").iterdir())
    if len(quarantine) != 1:
        raise RecipeError(f"{len(quarantine)} Quantbase quarantine plans in {root}")
    tool = str(REPO / "tools/quantbase_generation.py")
    argv = ["plan", str(converted / "source"), str(root)]
    argv += ["--as-of-date", values["cutoff"], "--quarantine-plan-id", quarantine[0]]
    argv += ["--expected-file-count", str(report["csv_file_count"])]
    argv += ["--expected-record-count", str(report["csv_record_count"])]
    argv += ["--native-manifest", str(converted / "native-manifest.json")]
    # publish in this world only: the ledger and targets read the run's published artifacts
    plan, generation = _plan_and_stage(tool, root, argv)
    _run(tool, "publish", plan, generation)


WARNINGS = "release-warnings.txt"


def identity_arguments(
    books: Mapping[str, Any], known: Mapping[str, Any]
) -> tuple[list[str], dict[str, Any], list[str]]:
    """``--accept-identity-review`` per warned book: no person in the loop, and a FAIL still stops.

    A REVIEW whose warnings the previous release already recorded carries that reason forward; a new warning is
    accepted as unreviewed and returned for the release report.  Returns the arguments, the rows to carry to the
    next cycle, and the new warnings.
    """

    found: list[str] = []
    rows: dict[str, Any] = {}
    new: list[str] = []
    failed: list[str] = []
    for book, result in sorted(books.items()):
        if result["decision"] == "PASS":
            continue
        warned = sorted(c["check"] for c in result["checks"] if c["status"] != "PASS")
        if result["decision"] != "REVIEW":
            failed.append(f"{book} {result['decision']} {warned}")
            continue
        row = known.get(book)
        if not row or set(warned) - set(row["checks"]):
            reason = f"new warning, not reviewed: {', '.join(warned)}"
            row = {"checks": warned, "reason": reason}
            new.append(f"Portfolio123 book {book}: {reason}")
        rows[book] = row
        found += ["--accept-identity-review", f"{book}={row['reason']}"]
    if failed:
        raise RecipeError("Portfolio123 identity check failed: " + "; ".join(failed))
    return found, rows, new


def provider_p123(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    world = Path(values["world"])
    root = world / "dataP123"
    # the published (current) generation, read from the live root; never written there
    published = Path(expand(step["previous"], values))
    pointer = (published / "CURRENT.json").read_bytes()
    current = json.loads(pointer)["generation_id"]
    _carry(published / "generations" / current, root / "generations" / current)
    write_once(root / "CURRENT.json", pointer)
    capture = Path(expand(step["capture"], values))
    identity = Path(expand(step["identity"], values))
    decisions = sorted(identity.glob("book-identity-decisions-*.json"))
    if len(decisions) != 1:
        raise RecipeError(f"{len(decisions)} identity decision files in {identity}")
    # what the previous release recorded, carried with p123-inputs; a declaration only seeds the first cycle
    reviews = world / "p123-inputs/identity-reviews.json"
    known: dict[str, Any] = {"books": {}, "no_transactions": {}}
    seed = values.get("p123_identity_review")
    for source in (reviews, Path(seed) if seed else None):
        if source and source.is_file():
            known = {**known, **_json(source)}
            break
    harvest = Path(values["har_root"])
    if not next(harvest.rglob("*.har"), None):
        raise RecipeError(f"no retained Portfolio123 HAR under {harvest}")
    # p123-inputs is carried whole, so the next cycle finds them through this note
    write_once(world / "p123-inputs/har-root.txt", harvest.as_posix().encode())
    argv = ["plan"]
    argv += [str(world / "p123-inputs/legacy-root"), values["har_root"], str(root)]
    argv += ["--as-of-date", values["cutoff"]]
    argv += ["--expected-current-generation-id", current]
    argv += ["--transaction-capture", str(capture)]
    argv += ["--identity-decisions", str(decisions[0])]
    for book, reason in sorted(known["no_transactions"].items()):
        argv += ["--no-transactions-book", f"{book}={reason}"]
    accepted, rows, new = identity_arguments(
        _json(decisions[0])["books"], known["books"]
    )
    argv += accepted
    # the next cycle reads these from the carried p123-inputs, so no one declares them again
    (world / "p123-inputs").mkdir(parents=True, exist_ok=True)
    reviews.write_text(
        json.dumps({**known, "books": {**known["books"], **rows}}, indent=1),
        encoding="utf-8",
    )
    if new:
        print("\n".join(f"WARNING: {line}" for line in new), flush=True)
        with (world / WARNINGS).open("a", encoding="utf-8") as report:
            report.writelines(f"{line}\n" for line in new)
    _plan_and_stage(str(REPO / "tools/portfolio123_generation.py"), root, argv)


def fx_rates(step: Mapping[str, Any], values: Mapping[str, str]) -> None:
    """Stable-coin and fiat rate generations; range start and policy follow the previous ones."""

    tool = str(REPO / "tools/portfolio_fx_rates.py")
    for item in step["sets"]:
        before = Path(expand(item["previous"], values))
        start = _json(before / "catalog.json")["coverage"]["observed_start"]
        argv = [tool, "--raw", expand(item["raw"], values)]
        argv += ["--output-root", expand(item["output_root"], values)]
        argv += ["--observed-start", start, "--observed-end", values["cutoff"]]
        if "fiat_symbol" in item:
            argv += ["--fiat-symbol", item["fiat_symbol"]]
            argv += ["--fiat-currency", item["fiat_currency"]]
            argv += ["--fiat-policy", str(before / "policy.json")]
        _run(*argv)


BUILDERS = {
    "provider_ibkr": provider_ibkr,
    "provider_schwab": provider_schwab,
    "provider_quantbase": provider_quantbase,
    "provider_p123": provider_p123,
    "fx_rates": fx_rates,
}
