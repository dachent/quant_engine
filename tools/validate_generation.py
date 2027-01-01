"""Acceptance MVP: validate one control-panel generation (corrective program WS5).

    python tools/validate_generation.py <generation_dir>
        [--out findings.json]
        [--strategy-basis strategy-basis-declaration.json --sleeve-facts facts.json]

Reads the generation's published outputs (report payload, panel payload, shell and
candidate record), runs every deterministic acceptance check in
``acceptance/validate/checks.py`` and writes the findings document defined by
``state/briefs/findings-contract.md``:

    {"schema": "qe-validate-generation/1", "generation_id", "generation_dir",
     "validator_commit", "expected_baseline_sha256", "summary", "findings"}

Exit status: 0 = no ``BLOCKER_*`` finding, 1 = at least one blocker, 2 = usage, IO or
contract error. The validator never writes inside a generation directory; without
``--out`` it writes ``<generations-root>/../validation/<generation_id>/findings.json``.

Standard library only. It deliberately imports none of the production report or
panel builders: it judges their outputs and must not share their code (plan v5 4.5A).
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

_REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

from acceptance.validate.checks import (  # noqa: E402
    BLOCKERS,
    CHECKS,
    CLASSES,
    Context,
    Finding,
    owner_view,
    FactsSources,
    bind_admission_receipt,
    StrategyBasisRefusal,
    findings_document,
    load_facts_sources,
    parse_strategy_basis,
    plausibility as plausibility,
    rollup,
    run_checks,
    to_date,
    WARNING,
)
from acceptance.validate.generation import (  # noqa: E402
    GenerationError,
    is_placeholder,
    load_generation,
)

EXIT_OK = 0
EXIT_BLOCKERS = 1
EXIT_ERROR = 2


class ContractError(Exception):
    """An input violates its contract; the runner exits with status 2."""


def _read_json(path: Path, label: str) -> tuple[Any, str]:
    if not path.is_file():
        raise ContractError(f"{label} does not exist: {path}")
    if is_placeholder(path):
        raise ContractError(
            f"{label} is a cloud placeholder (make it resident): {path}"
        )
    raw = path.read_bytes()
    try:
        return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ContractError(f"{label} is not valid UTF-8 JSON: {exc}") from exc


def load_corrections(path: Path) -> list[dict[str, Any]]:
    value, _ = _read_json(path, "corrections file")
    records = value.get("corrections") if isinstance(value, dict) else value
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise ContractError("corrections file must be a list of objects")
    return records


def validator_commit() -> str:
    override = os.environ.get("QE_VALIDATOR_COMMIT")
    if override:
        return override
    here = Path(__file__).resolve().parent
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=here,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return "UNKNOWN"
    commit = completed.stdout.strip()
    return commit if len(commit) == 40 else "UNKNOWN"


def default_out(gen_dir: Path, generation_id: str) -> Path | None:
    if gen_dir.parent.name != "generations":
        return None
    return gen_dir.parent.parent / "validation" / generation_id / "findings.json"


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(value, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "wb") as handle:
        handle.write(content.encode("utf-8"))
    os.replace(temporary, path)


REGISTER_PATH = _REPOSITORY_ROOT / "acceptance" / "validate" / "unreachable.json"


def _register_entries() -> list[dict[str, Any]]:
    """The one register (#895/#908); absent means nothing is classified."""

    if not REGISTER_PATH.is_file():
        return []
    try:
        entries = json.loads(REGISTER_PATH.read_bytes()).get("entries") or []
    except (OSError, ValueError, AttributeError):
        return []  # an unreadable register classifies nothing: every finding is real
    return list(entries) if isinstance(entries, list) else []


def _history(out: Path) -> list[tuple[str, dict[str, Any]]]:
    """Retained findings of earlier generations beside this one, oldest first."""

    root = out.parent.parent
    if root.name != "validation":
        return []  # only the retained validation/<generation>/ siblings, never a glob of unrelated dirs
    found: list[tuple[float, str, dict[str, Any]]] = []
    for path in root.glob("*/findings.json"):
        if path.resolve() == out.resolve():
            continue
        try:
            found.append(
                (
                    path.stat().st_mtime,
                    path.parent.name[:12],
                    json.loads(path.read_bytes()),
                )
            )
        except (OSError, ValueError):
            continue
    return [(label, doc) for _, label, doc in sorted(found, key=lambda t: (t[0], t[1]))]


def _also(paths: Sequence[Path]) -> list[dict[str, Any]]:
    extra: list[dict[str, Any]] = []
    for path in paths:
        value, _ = _read_json(path, "--also-findings document")
        rows = value.get("findings") if isinstance(value, dict) else None
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ContractError(f"--also-findings {path} has no findings list")
        label = path.parent.name[:12] or path.stem
        extra += [{**r, "entity": f"{label}:{r.get('entity')}"} for r in rows]
    return extra


def make_owner_view(
    out: Path,
    document: dict[str, Any],
    findings: Sequence[Finding],
    also: Sequence[dict[str, Any]] = (),
) -> dict[str, Any]:
    # derived target findings join the owner view only; findings.json stays the panel's own
    combined = {**document, "findings": [*document["findings"], *also]}
    return owner_view.build.build_owner_view(
        combined,
        messages=[*(f.message for f in findings), *("" for _ in also)],
        register=_register_entries(),
        history=_history(out),
    )


def write_owner_view(out: Path, view: dict[str, Any]) -> None:
    """Sidecars beside findings.json: owner-view.json/.md/.js (never inside a generation)."""

    _write_json(out.with_name("owner-view.json"), view)
    for name, text in (
        ("owner-view.md", owner_view.build.render_markdown(view)),
        ("owner-view.js", owner_view.build.render_js(view)),
    ):
        target = out.with_name(name)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_bytes(text.encode("utf-8"))
        os.replace(temporary, target)


def _ascii(text: str) -> str:
    return text.encode("ascii", "backslashreplace").decode("ascii")


def _print_summary(findings: Sequence[Finding], out: Path, generation_id: str) -> None:
    counts = {klass: 0 for klass in CLASSES}
    for finding in findings:
        counts[finding.klass] += 1
    print(f"validate_generation: generation {generation_id}")
    print("  " + "  ".join(f"{klass}={count}" for klass, count in counts.items()))
    details = rollup(findings)
    print(
        "  defect ids: "
        + ", ".join(f"{k}({v})" for k, v in details["by_defect"].items())
    )
    for finding in findings:
        if finding.klass in BLOCKERS:
            print(
                _ascii(
                    f"  {finding.klass} {finding.check_id} [{finding.entity}] {finding.message}"
                )
            )
    print(f"  findings written to {out}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate one control-panel generation (acceptance MVP)."
    )
    parser.add_argument("generation_dir", type=Path)
    parser.add_argument(
        "--candidate",
        action="store_true",
        help="the directory is a panel CANDIDATE (G2, before publication): it has no "
        "generation.json, so the checks that compare the manifest with the files are "
        "not run; they run on the published generation at the findings-panel stage",
    )
    parser.add_argument("--out", type=Path, help="findings document path")
    parser.add_argument("--details-out", type=Path, help="findings with messages")
    parser.add_argument(
        "--reachability-evidence",
        type=Path,
        help="after a published release with no blockers, write which checks passed it "
        "(commit the file as acceptance/validate/reachability-evidence.json)",
    )
    parser.add_argument(
        "--also-findings",
        type=Path,
        action="append",
        default=[],
        help="a derived qe-release-findings/1 document (one per target) whose findings "
        "are added to the owner view; never to findings.json",
    )
    parser.add_argument("--cutoff", help="declared financial cutoff (YYYY-MM-DD)")
    parser.add_argument("--crosswalk", type=Path, help="account/strategy crosswalk")
    parser.add_argument("--release-pointer", type=Path, help="CURRENT_RELEASE.json")
    parser.add_argument("--corrections", type=Path, help="correction records (#326)")
    parser.add_argument(
        "--provider-ledger",
        type=Path,
        help="provider-ledger.json the generation was built from: the governed source "
        "of each strategy's opening capital anchor for the CAGR window check",
    )
    parser.add_argument(
        "--owner-eyes",
        choices=("off", "warn", "block"),
        default="warn",
        help="the owner-eyes plausibility rules (#912): warn (default) lists their hits as "
        "WARNING and leaves the exit status alone; block makes a hit block, after the rules "
        "are calibrated on a release payload; off skips them",
    )
    parser.add_argument(
        "--admission-receipt",
        type=Path,
        help="the provider ledger's admit-or-declare-receipt.json: a finite provider "
        "absent from the crosswalk is exempt from the source-clock row only when every "
        "one of its dispositions there is EXCLUDE / NO_CURRENT_PRODUCT_CONSUMER / "
        "NO_CURRENT_PRODUCT_EFFECT",
    )
    parser.add_argument(
        "--strategy-basis",
        type=Path,
        help="strategy-basis-declaration/1 the generation was built with (#624): the "
        "named strategies' rows are validated against an independent sleeve derivation",
    )
    parser.add_argument(
        "--sleeve-facts",
        type=Path,
        help="sleeve-account-facts the declared sleeve rows are derived from",
    )
    parser.add_argument(
        "--ibkr-root",
        type=Path,
        help="the dataIBKR root: the facts are bound to the catalog of the generation "
        "the provider ledger records",
    )
    parser.add_argument(
        "--tag-map",
        type=Path,
        help="the nested-strategy tag map the facts' tag_map_sha256 must equal",
    )
    parser.add_argument(
        "--no-discover",
        action="store_true",
        help="do not look outside the generation for pointer/crosswalk/release",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return EXIT_OK if exc.code == 0 else EXIT_ERROR
    try:
        corrections = (
            load_corrections(args.corrections) if args.corrections is not None else None
        )
        provider_ledger: dict[str, Any] | None = None
        if args.provider_ledger is not None:
            try:
                loaded = json.loads(args.provider_ledger.read_bytes())
            except (OSError, ValueError) as exc:
                raise ContractError(f"--provider-ledger is unreadable: {exc}") from exc
            if not isinstance(loaded, dict) or not isinstance(
                loaded.get("capital_anchors"), list
            ):
                raise ContractError("--provider-ledger carries no capital_anchors list")
            provider_ledger = loaded
        provider_receipt: dict[str, Any] | None = None
        if args.admission_receipt is not None:
            try:
                provider_receipt = bind_admission_receipt(
                    args.admission_receipt, args.provider_ledger
                )
            except StrategyBasisRefusal as exc:
                raise ContractError(f"--admission-receipt is unusable: {exc}") from exc
        strategy_basis: dict[str, str] | None = None
        if args.strategy_basis is not None:
            try:
                strategy_basis = parse_strategy_basis(args.strategy_basis.read_bytes())
            except (OSError, StrategyBasisRefusal) as exc:
                raise ContractError(f"--strategy-basis is unusable: {exc}") from exc
        sleeve_facts: dict[str, Any] | None = None
        if args.sleeve_facts is not None:
            try:
                facts = json.loads(args.sleeve_facts.read_bytes())
            except (OSError, ValueError) as exc:
                raise ContractError(f"--sleeve-facts is unreadable: {exc}") from exc
            if not isinstance(facts, dict):
                raise ContractError("--sleeve-facts is not an object")
            sleeve_facts = facts
        facts_sources: FactsSources | None = None
        if sleeve_facts is not None and provider_ledger is not None:
            try:
                facts_sources = load_facts_sources(
                    provider_ledger, sleeve_facts, args.ibkr_root, args.tag_map
                )
            except StrategyBasisRefusal as exc:
                raise ContractError(f"the sleeve facts cannot be bound: {exc}") from exc
        generation = load_generation(
            args.generation_dir,
            discover=not args.no_discover,
            crosswalk_path=args.crosswalk,
            release_pointer_path=args.release_pointer,
            candidate_only=args.candidate,
        )
        generation_id = (
            generation.gen_dir.name
            if args.candidate
            else generation.manifest.get("generation_id")
        )
        if not isinstance(generation_id, str) or not generation_id:
            raise ContractError("generation.json has no generation_id")
        cutoff_text, cutoff_source = next(
            (
                (value, source)
                for value, source in (
                    (args.cutoff, "--cutoff"),
                    (generation.report.get("calculation_cutoff_date"), "report"),
                    (generation.panel.get("meta", {}).get("portfolio_as_of"), "panel"),
                )
                if value
            ),
            (None, ""),
        )
        cutoff = to_date(cutoff_text)
        if cutoff is None:
            raise ContractError("no declared cutoff could be determined")
        out = args.out or default_out(generation.gen_dir, generation_id)
        if out is None:
            raise ContractError(
                "--out is required when the generation is not under a generations/ root"
            )
        if _inside(out, generation.gen_dir):
            raise ContractError("refusing to write findings inside the generation")
    except (ContractError, GenerationError) as exc:
        print(_ascii(f"validate_generation: ERROR: {exc}"), file=sys.stderr)
        return EXIT_ERROR
    context = Context(
        gen=generation,
        cutoff=cutoff,
        cutoff_source=cutoff_source,
        corrections=corrections,
        provider_ledger=provider_ledger,
        provider_receipt=provider_receipt,
        owner_eyes=args.owner_eyes.upper(),
        strategy_basis=strategy_basis,
        sleeve_facts=sleeve_facts,
        facts_sources=facts_sources,
    )
    findings = run_checks(context)
    document = findings_document(
        generation_id=generation_id,
        generation_dir=str(generation.gen_dir),
        validator_commit=validator_commit(),
        expected_baseline_sha256=None,
        findings=findings,
    )
    try:
        view = make_owner_view(  # before any file is written
            out, document, findings, _also(args.also_findings)
        )
        _write_json(out, document)
        write_owner_view(out, view)
        if args.details_out is not None:
            if _inside(args.details_out, generation.gen_dir):
                raise ContractError("refusing to write details inside the generation")
            _write_json(
                args.details_out,
                {
                    "generation_id": generation_id,
                    "cutoff": cutoff.isoformat(),
                    "cutoff_source": cutoff_source,
                    "reference_notes": generation.external.notes,
                    "rollup": rollup(findings),
                    "findings": [
                        {**finding.as_json(), "message": finding.message}
                        for finding in findings
                    ],
                },
            )
        if args.reachability_evidence is not None:
            if args.candidate or any(f.klass in BLOCKERS for f in findings):
                raise ContractError(
                    "reachability evidence needs a published generation with no blocker"
                )
            failed = {f.check_id for f in findings if f.klass != WARNING}
            _write_json(
                args.reachability_evidence,
                {
                    "schema": "validator-reachability-evidence-v1",
                    "generation_id": generation_id,
                    "cutoff": cutoff.isoformat(),
                    "validator_commit": document["validator_commit"],
                    "checks": sorted(name for name, _ in CHECKS if name not in failed),
                },
            )
    except (OSError, ContractError, owner_view.build.ReconciliationError) as exc:
        print(_ascii(f"validate_generation: ERROR: {exc}"), file=sys.stderr)
        return EXIT_ERROR
    _print_summary(findings, out, generation_id)
    return EXIT_BLOCKERS if any(f.klass in BLOCKERS for f in findings) else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
