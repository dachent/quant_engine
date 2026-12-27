"""Real-root post-commit verification (RELEASE-DRIVER-001, block B10).

Replaces the hand-run ``t_post_real.sh`` and the post-commit half of ``t_commit_real.sh``.
After ``data_pipeline.py execute --commit`` finished on the real roots, this runs, in order,

1. a check of the commit result (``COMMITTED``, the spec that was committed) and of the
   pointers: ``CURRENT_RELEASE`` names the committed release, which is not the cycle's
   predecessor, the predecessor's release directory is still present, no release
   directory other than the committed one appeared, and every pointer the pre-commit
   snapshot recorded is accounted for;
2. ``portfolio_qc.py --profile post-release-verify`` (the receipt must be PASS for this
   spec, release and preflight receipt);
3. ``data_recovery_rehearsal.py`` and ``verify_release_restore.py`` against the same real
   spec, each into its own fresh root;

and writes one create-only receipt. Every tool's exit code is read directly. The
repository must be clean at ``--harness-code-commit`` before the first step and after the
last; any difference is a refusal, never a warning.

Inputs come from the run: the resolved-cycle file (``qe-release-resolved-cycle/1``; only
``predecessor``, ``cycle_manifest_sha256`` and ``scratch`` are read) and the stage outputs the
driver already holds. No release id, worktree path or provider name is written here, and the
receipt carries file names only, never absolute paths.

Usage::

    python tools/release_post_commit.py verify --resolved-cycle F --spec production-spec.json
        --commit-result execute-commit.json --pre-pointers pointers-after-dry-run.json
        --preflight-evidence-dir production/evidence --post-evidence-dir production/post-release-evidence
        --rehearsal-root DIR --clean-room DIR --harness-code-commit SHA
        --post-pointers post-commit-pointers.json --out post-commit-verify.json

Exit 0 on success, 1 on a refusal or a failed step, 2 on a usage error.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Sequence
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import release_driver

RESOLVED_SCHEMA = "qe-release-resolved-cycle/1"
RECEIPT_SCHEMA = "qe-post-commit-verify/1"
REHEARSAL_SCHEMA = "qe-post-commit-rehearsal/1"
REHEARSAL_STEPS = ("recovery-rehearsal", "clean-room-restore")
RESOLVED_SCHEMA_FILE = (
    Path(__file__).resolve().parents[1]
    / "schemas"
    / "portfolio"
    / "release-resolved-cycle.schema.json"
)
POST_VERIFY_KIND = "portfolio-post-release-verify-v1"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_HEX40 = re.compile(r"^[0-9a-f]{40}$")


class Refusal(Exception):
    """Post-commit verification cannot be established; nothing is claimed."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_object(path: Path, what: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise Refusal(f"{what} is unreadable: {path.name}") from exc
    if not isinstance(value, dict):
        raise Refusal(f"{what} is not a JSON object: {path.name}")
    return value


def _hex(value: object, pattern: re.Pattern[str], what: str) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise Refusal(f"{what} is not a lowercase hex digest")
    return value


def load_resolved_cycle(path: Path) -> dict[str, Any]:
    cycle = _read_object(path, "resolved cycle")
    if cycle.get("schema_version") != RESOLVED_SCHEMA:
        raise Refusal(f"resolved cycle schema_version is not {RESOLVED_SCHEMA}")
    # the governed shape (B0 interface, as extended by B1/B2), so a file that no longer
    # matches the cycle manifest contract is refused here too
    import jsonschema  # type: ignore[import-untyped]

    problems = sorted(
        error.message
        for error in jsonschema.Draft202012Validator(
            _read_object(RESOLVED_SCHEMA_FILE, "resolved-cycle schema")
        ).iter_errors(cycle)
    )
    if problems:
        raise Refusal(f"resolved cycle does not match its schema: {problems[0]}")
    _hex(cycle.get("cycle_manifest_sha256"), _HEX64, "cycle_manifest_sha256")
    predecessor = cycle.get("predecessor")
    if not isinstance(predecessor, dict):
        raise Refusal("resolved cycle has no predecessor")
    _hex(predecessor.get("release_id"), _HEX64, "predecessor release_id")
    scratch = cycle.get("scratch")
    if not isinstance(scratch, str) or not os.path.isabs(scratch):
        raise Refusal("resolved cycle scratch is not an absolute path")
    return cycle


def check_commit_result(path: Path, spec_file: Path) -> str:
    """The commit finished COMMITTED for exactly this spec; returns the release id."""

    result = _read_object(path, "commit result")
    if result.get("release_state") != "COMMITTED":
        raise Refusal(f"release is not COMMITTED: {result.get('release_state')!r}")
    release_id = _hex(result.get("release_id"), _HEX64, "commit result release_id")
    if result.get("spec_sha256") != _sha(spec_file.read_bytes()):
        raise Refusal("commit result names a different spec than the one verified")
    nodes = result.get("completed_nodes")
    if not isinstance(nodes, int) or isinstance(nodes, bool) or nodes <= 0:
        raise Refusal("commit result completed no nodes")
    return release_id


def committed_predecessor(spec: dict[str, Any], release_id: str) -> str:
    """The release this one succeeded, read from its committed release manifest.

    The cycle manifest names the predecessor it was planned against, which a
    corrective release (R3c after R3) makes stale; the committed manifest's
    ``previous_authority`` is what the commit actually recorded.
    """

    coordination = Path(spec["coordination_root"])
    current = _read_object(coordination / "CURRENT_RELEASE.json", "CURRENT_RELEASE")
    path = coordination / "releases" / release_id / "release.json"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise Refusal("the committed release manifest is unreadable") from exc
    if _sha(raw) != current.get("release_manifest_sha256"):
        raise Refusal("the release manifest is not the one CURRENT_RELEASE names")
    # parse the bytes that were hashed, never a second read of the file
    try:
        manifest = json.loads(raw)
    except ValueError as exc:
        raise Refusal("the committed release manifest is not JSON") from exc
    if not isinstance(manifest, dict):
        raise Refusal("the committed release manifest is not a JSON object")
    previous = manifest.get("previous_authority")
    if manifest.get("release_id") != release_id or not isinstance(previous, dict):
        raise Refusal("the committed release manifest names no previous authority")
    return _hex(previous.get("release_id"), _HEX64, "previous_authority release_id")


def check_pointers(
    spec: dict[str, Any],
    before: dict[str, Any],
    after: dict[str, Any],
    release_id: str,
    predecessor_id: str,
) -> list[str]:
    """Pointers that moved. Refuses unless the commit, and only the commit, moved them."""

    if release_id == predecessor_id:
        raise Refusal("committed release is the predecessor release")
    current = _read_object(
        Path(spec["coordination_root"]) / "CURRENT_RELEASE.json", "CURRENT_RELEASE"
    )
    if current.get("release_id") != release_id or current.get("state") != "COMMITTED":
        raise Refusal(
            "CURRENT_RELEASE does not name the committed release as COMMITTED"
        )
    _hex(current.get("release_manifest_sha256"), _HEX64, "release_manifest_sha256")
    if set(before) != set(after):
        raise Refusal("pointer snapshots cover different pointers")
    moved = [
        key
        for key in sorted(before)
        if key != "release_dirs" and before[key] != after[key]
    ]
    if "CURRENT_RELEASE" not in moved:
        raise Refusal("CURRENT_RELEASE did not move across the commit")
    before_dirs, after_dirs = set(before["release_dirs"]), set(after["release_dirs"])
    # the dry run already prepared the release directory, so it is usually in both
    # snapshots; anything else that appeared is not this commit's
    if release_id not in after_dirs:
        raise Refusal("the committed release directory is absent after the commit")
    if after_dirs - before_dirs - {release_id}:
        raise Refusal(
            f"release directories added by the commit differ: {sorted(after_dirs - before_dirs - {release_id})}"
        )
    if before_dirs - after_dirs:
        raise Refusal(
            f"release directories vanished: {sorted(before_dirs - after_dirs)}"
        )
    if predecessor_id not in after_dirs:
        raise Refusal(
            "the predecessor release directory is not present after the commit"
        )
    return moved


def single_receipt(directory: Path, what: str) -> Path:
    receipts = sorted(directory.glob("*.json")) if directory.is_dir() else []
    if len(receipts) != 1:
        raise Refusal(f"{what} must hold exactly one receipt, found {len(receipts)}")
    return receipts[0]


def check_post_verify(
    log: Path,
    evidence_dir: Path,
    spec_file: Path,
    release_id: str,
    preflight: Path,
    authority_sha256: str,
) -> str:
    """The receipt portfolio_qc reported is PASS for this spec, release and preflight."""

    lines = [
        line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    try:
        summary = json.loads(lines[-1])
    except (IndexError, ValueError) as exc:
        raise Refusal("post-release-verify printed no JSON summary") from exc
    receipt_id = summary.get("receipt_id")
    if (
        summary.get("status") != "PASS"
        or summary.get("profile") != "post-release-verify"
    ):
        raise Refusal("post-release-verify did not report PASS")
    receipt = _read_object(
        evidence_dir / str(summary.get("receipt_file")), "post-release receipt"
    )
    committed = receipt.get("committed_release")
    state = receipt.get("production_state")
    authority = state.get("authority") if isinstance(state, dict) else None
    if (
        receipt.get("kind") != POST_VERIFY_KIND
        or receipt.get("status") != "PASS"
        or receipt.get("receipt_id") != receipt_id
        or not isinstance(committed, dict)
        or committed.get("release_id") != release_id
        or receipt.get("spec_sha256") != _sha(spec_file.read_bytes())
        or receipt.get("preflight_receipt_sha256") != _sha(preflight.read_bytes())
        or not isinstance(authority, dict)
        or authority.get("sha256") != authority_sha256
    ):
        raise Refusal(
            "post-release receipt does not match this spec, release or preflight"
        )
    return str(receipt_id)


def repo_identity(
    repo: Path, scheme: str = release_driver.COMMIT_SCHEME
) -> tuple[str, bool]:
    """(identity, clean) of the repository the tools run from: HEAD under git-commit-v1,
    ``HEAD^{tree}`` under git-tree-v2 (the value the run's code identity is bound to)."""

    def git(*args: str) -> str:
        done = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, check=False
        )
        if done.returncode != 0:
            raise Refusal(f"git {args[0]} failed in the repository")
        return done.stdout

    revision = "HEAD^{tree}" if scheme == release_driver.TREE_SCHEME else "HEAD"
    return git("rev-parse", revision).strip(), not git("status", "--porcelain").strip()


def _create_only(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise Refusal(
            f"output exists and outputs are create-only: {path.name}"
        ) from exc


def _run_step(argv: Sequence[str], log: Path, repo: Path) -> int:
    log.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = log.open("xb")
    except FileExistsError as exc:
        raise Refusal(f"step log exists and logs are create-only: {log.name}") from exc
    with handle:
        return subprocess.run(
            list(argv), cwd=repo, stdout=handle, stderr=subprocess.STDOUT, check=False
        ).returncode


#: a step that reads what another one writes; every other step is independent
_AFTER = {"post-commit-validation": "post-commit-validate"}


def _run_side_by_side(
    plan: Sequence[tuple[str, list[str]]], log_dir: Path, repo: Path
) -> dict[str, int | Exception]:
    """Run the steps of ``plan`` at the same time: exit code, or why it could not run.

    A step in ``_AFTER`` waits for the one it reads from and does not run if that failed;
    the caller goes through the outcomes in plan order, so it meets the first failure first."""

    def step(name: str, argv: Sequence[str]) -> int | Exception:
        try:
            return _run_step(argv, log_dir / f"{name}.log", repo)
        except (Refusal, OSError) as exc:
            return exc

    def chain(steps: Sequence[tuple[str, list[str]]]) -> dict[str, int | Exception]:
        done: dict[str, int | Exception] = {}
        for name, argv in steps:
            before = done.get(_AFTER.get(name, ""), 0)
            done[name] = (
                step(name, argv)
                if before == 0
                else Refusal(f"{name} did not run: {_AFTER[name]} failed")
            )
        return done

    chains: dict[str, list[tuple[str, list[str]]]] = {}
    for name, argv in plan:
        chains.setdefault(_AFTER.get(name, name), []).append((name, argv))
    outcomes: dict[str, int | Exception] = {}
    with ThreadPoolExecutor(max_workers=max(1, len(chains))) as pool:
        for done in pool.map(chain, chains.values()):
            outcomes.update(done)
    return outcomes


def verify(args: argparse.Namespace) -> dict[str, Any]:
    repo = Path(args.repo_root).resolve()
    tools = Path(args.tools_dir).resolve() if args.tools_dir else repo / "tools"
    spec_file = Path(args.spec)
    spec = _read_object(spec_file, "production spec")
    cycle = load_resolved_cycle(Path(args.resolved_cycle))
    commit = _hex(args.harness_code_commit, _HEX40, "harness code commit")
    head, clean = repo_identity(repo, args.identity_scheme)
    if head != commit or not clean:
        raise Refusal("repository is not clean at the harness code commit")
    release_id = check_commit_result(Path(args.commit_result), spec_file)
    for target in (
        args.post_pointers,
        args.out,
        args.rehearsal_root,
        args.clean_room,
        args.post_findings,
        *([args.rehearsal_out] if args.rehearsal_out else []),
    ):
        if Path(target).exists():
            raise Refusal(
                f"output exists and outputs are create-only: {Path(target).name}"
            )
    before = _read_object(Path(args.pre_pointers), "pre-commit pointer snapshot")
    after = release_driver.pointer_snapshot(spec_file)
    predecessor_id = committed_predecessor(spec, release_id)
    moved = check_pointers(spec, before, after, release_id, predecessor_id)
    # the text mode json.dump of the hand-run snapshot, with LF line endings
    _create_only(
        Path(args.post_pointers),
        json.dumps(after, indent=1, sort_keys=True).encode("utf-8"),
    )
    preflight = single_receipt(Path(args.preflight_evidence_dir), "preflight evidence")
    post_dir = Path(args.post_evidence_dir)
    py = sys.executable
    spec_arg = str(spec_file)
    steps: list[dict[str, Any]] = []
    # Ruling F section 6: the validator is re-run on the committed release (explicit
    # pointer, own --out) and must show zero blockers and the pre-commit row set.
    validate_argv = list(args.validator_argv)
    if validate_argv[:1] == ["--"]:
        validate_argv = validate_argv[1:]
    if (
        not validate_argv
        or "--out" in validate_argv
        or "--release-pointer" in validate_argv
    ):
        raise Refusal(
            "the validator command after -- must be the pre-commit command "
            "without --out or --release-pointer"
        )
    coordination = Path(str(spec["coordination_root"]))
    revalidate = (
        (
            "post-commit-validate",
            [
                *validate_argv,
                "--release-pointer",
                str(coordination / "CURRENT_RELEASE.json"),
                "--out",
                str(args.post_findings),
            ],
        ),
        (
            "post-commit-validation",
            [
                py,
                str(tools / "post_commit_validation.py"),
                "--pre",
                str(args.pre_findings),
                "--post",
                str(args.post_findings),
            ],
        ),
    )
    plan: tuple[tuple[str, list[str]], ...] = (
        (
            "post-release-verify",
            [
                py,
                str(tools / "portfolio_qc.py"),
                "--profile",
                "post-release-verify",
                "--spec",
                spec_arg,
                "--preflight-receipt",
                str(preflight),
                "--evidence-dir",
                str(post_dir),
            ],
        ),
        *revalidate,
        (
            "recovery-rehearsal",
            [
                py,
                str(tools / "data_recovery_rehearsal.py"),
                "--spec",
                spec_arg,
                "--release-id",
                release_id,
                "--output-root",
                args.rehearsal_root,
                "--harness-code-commit",
                commit,
            ],
        ),
        (
            "clean-room-restore",
            [
                py,
                str(tools / "verify_release_restore.py"),
                "--spec",
                spec_arg,
                "--clean-room",
                args.clean_room,
            ],
        ),
    )
    if args.published_panel_dir:
        # #912: render the published panel and compare the DOM with its payload (optional so
        # existing drivers keep their step list; the driver passes the published panel dir).
        plan = (
            *plan,
            (
                "published-render",
                [
                    py,
                    str(tools / "published_render_check.py"),
                    "--panel-dir",
                    str(args.published_panel_dir),
                    "--out-dir",
                    str(post_dir / "published-render"),
                ],
            ),
        )
    non_blocking = bool(args.rehearsal_out)
    rehearsal_plan = tuple(item for item in plan if item[0] in REHEARSAL_STEPS)
    if non_blocking:
        # the rehearsal runs after the receipt is written and can no longer refuse the release
        plan = tuple(item for item in plan if item[0] not in REHEARSAL_STEPS)
    post_receipt_id = ""
    codes = _run_side_by_side(plan, Path(args.log_dir), repo)
    for name, _argv in plan:
        log = Path(args.log_dir) / f"{name}.log"
        outcome = codes[name]
        if isinstance(outcome, Exception):
            raise outcome
        code = outcome
        steps.append({"step": name, "rc": code, "log_sha256": _sha(log.read_bytes())})
        if code != 0:
            raise Refusal(f"{name} exited {code}")
        if name == "post-release-verify":
            post_receipt_id = check_post_verify(
                log,
                post_dir,
                spec_file,
                release_id,
                preflight,
                str(after["CURRENT_RELEASE"]),
            )
    head_after, clean_after = repo_identity(repo, args.identity_scheme)
    if head_after != commit or not clean_after:
        raise Refusal("repository changed while post-commit verification ran")
    receipt = {
        "schema_version": RECEIPT_SCHEMA,
        "cycle_manifest_sha256": cycle["cycle_manifest_sha256"],
        "harness_code_commit": commit,
        "moved_pointers": moved,
        "post_commit_findings_sha256": _sha(Path(args.post_findings).read_bytes()),
        "post_release_receipt_id": post_receipt_id,
        "cycle_predecessor_release_id": cycle["predecessor"]["release_id"],
        "pre_commit_findings_sha256": _sha(Path(args.pre_findings).read_bytes()),
        "predecessor_release_id": predecessor_id,
        "published_render_checked": bool(args.published_panel_dir),
        "rehearsal": "NON_BLOCKING" if non_blocking else "BLOCKING",
        "release_id": release_id,
        "spec_sha256": _sha(spec_file.read_bytes()),
        "steps": steps,
    }
    _create_only(
        Path(args.out), (json.dumps(receipt, indent=1, sort_keys=True) + "\n").encode()
    )
    if non_blocking:
        run_rehearsal(rehearsal_plan, args, repo, release_id)
    return receipt


def run_rehearsal(
    plan: Sequence[tuple[str, list[str]]],
    args: argparse.Namespace,
    repo: Path,
    release_id: str,
) -> dict[str, Any]:
    """Run the recovery rehearsal and the clean-room restore after the release is verified.

    The outcome is recorded in its own create-only receipt and never refuses: a failed or crashed rehearsal is a
    finding for the owner, not a reason to stop a verified release (RULING-D 5.2). Every step runs even if an
    earlier one failed, so one pass names every failure.
    """

    steps: list[dict[str, Any]] = []
    codes = _run_side_by_side(plan, Path(args.log_dir), repo)
    for name, _argv in plan:
        entry: dict[str, Any] = {"step": name}
        try:
            outcome = codes[name]
            if isinstance(outcome, Exception):
                raise outcome
            entry["rc"] = outcome
            entry["log_sha256"] = _sha(
                (Path(args.log_dir) / f"{name}.log").read_bytes()
            )
        except (Refusal, OSError) as exc:
            entry["rc"] = -1
            entry["error"] = str(exc)[:300]
        steps.append(entry)
    receipt: dict[str, Any] = {
        "schema_version": REHEARSAL_SCHEMA,
        "release_id": release_id,
        "status": "PASS" if all(item["rc"] == 0 for item in steps) else "FAIL",
        "blocking": False,
        "steps": steps,
    }
    try:
        _create_only(
            Path(args.rehearsal_out),
            (json.dumps(receipt, indent=1, sort_keys=True) + "\n").encode(),
        )
    except (Refusal, OSError) as exc:
        receipt["status"] = "FAIL"
        print(
            f"release-post-commit: rehearsal receipt not written: {exc}",
            file=sys.stderr,
        )
    return receipt


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verify")
    for flag in (
        "resolved-cycle",
        "spec",
        "commit-result",
        "pre-pointers",
        "preflight-evidence-dir",
        "post-evidence-dir",
        "rehearsal-root",
        "clean-room",
        "harness-code-commit",
        "post-pointers",
        "pre-findings",
        "post-findings",
        "log-dir",
        "out",
    ):
        v.add_argument(f"--{flag}", required=True)
    v.add_argument(
        "--rehearsal-out",
        default=None,
        help="run the rehearsal after the receipt and record it here; it never refuses the release",
    )
    v.add_argument(
        "--identity-scheme",
        choices=(release_driver.COMMIT_SCHEME, release_driver.TREE_SCHEME),
        default=release_driver.COMMIT_SCHEME,
        help="what --harness-code-commit names: the commit (git-commit-v1) or HEAD^{tree} (git-tree-v2)",
    )
    v.add_argument("--repo-root", default=str(Path(__file__).resolve().parents[1]))
    v.add_argument("--tools-dir", default=None)
    v.add_argument(
        "--published-panel-dir",
        default=None,
        help="published panel directory; when given the rendered-UI check runs (#912)",
    )
    v.add_argument(
        "validator_argv",
        nargs=argparse.REMAINDER,
        help="after --: the pre-commit validate_generation command",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        receipt = verify(args)
    except (Refusal, release_driver.Refusal, OSError, KeyError, TypeError) as exc:
        print(f"release-post-commit: FAIL: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"release_id": receipt["release_id"], "status": "PASS"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
