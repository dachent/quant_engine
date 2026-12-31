"""The capture step of the one command: what is needed, one sign-in, check and build per login, release.

    python tools/release_capture.py list --data-root <root>
    python tools/release_capture.py run --config <cycle.json> --cutoff <D>

``list`` prints every login, source, item and the last release's file count before anyone signs in.
``run`` takes one login at a time: fetch what is missing (``capture_commands`` in the cycle config,
else it names the tool and folder), check every file, build that provider's generation in a throwaway
world, and only then print ``RELEASE <LOGIN>``.  Released logins are recorded with every file's hash;
a resume verifies them and fetches nothing.

Nothing here types, reads or stores a password, token or session header.

Exit code: 0 every login released; 1 a login must be kept open; 3 sign-ins are needed.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ElementTree
import zipfile

try:  # run as a script or imported as ``tools.release_capture``
    import capture_refresh
    import capture_required_list
    from capture_inventory import shortfalls
    from capture_pipeline import MANIFEST_NAME, Source, item_gaps, load_sources, sha256_file
except ImportError:  # pragma: no cover
    from tools import capture_refresh, capture_required_list
    from tools.capture_inventory import shortfalls
    from tools.capture_pipeline import (
        MANIFEST_NAME,
        Source,
        item_gaps,
        load_sources,
        sha256_file,
    )

REPO = Path(__file__).resolve().parents[1]
CONTRACT = REPO / "contracts" / "capture-sources-v1.json"
# provider -> recipe steps that build its generation, and the folders of ``captures`` they read
BUILDS = {
    "SCHWAB": (("provider-schwab",), ("dataSchwab",)),
    "IBKR": (("provider-ibkr",), ("dataIBKR", "xBin")),
    "QUANTBASE": (("provider-quantbase",), ("quantbase",)),
    "PORTFOLIO123": (("p123-inputs", "provider-p123"), ("p123",)),
    "MATRIXPORT": (
        (
            "captured-matrixport",
            "matrixport-spec",
            "matrixport-exclusions",
            "matrixport-generation",
        ),
        ("dataMatrixport",),
    ),
}

Build = Callable[[Path, str, Sequence[str]], str]


def broken(path: Path) -> str:
    """Why the file is not a whole download, or "". Text and CSV carry no end mark: their hashes and
    row counts catch a cut."""

    kind = path.suffix.lower()
    try:
        if not path.stat().st_size:
            return "EMPTY"
        if kind in (".json", ".har"):
            json.loads(path.read_bytes().decode("utf-8-sig"))
        elif kind == ".jsonl":
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                if line.strip():
                    json.loads(line)
        elif kind == ".xml":
            ElementTree.parse(path)  # noqa: S314 - our own download
        elif kind in (".zip", ".xlsx"):
            with zipfile.ZipFile(path) as archive:
                if archive.testzip() is not None:
                    return "BAD_ARCHIVE"
        elif kind == ".pdf":
            if b"%%EOF" not in path.read_bytes()[-2048:]:
                return "TRUNCATED_PDF"
    except (OSError, ValueError, ElementTree.ParseError, zipfile.BadZipFile):
        return "UNREADABLE"
    return ""


def logins(sources: Mapping[str, Source]) -> dict[str, list[Source]]:
    """Login name -> the sources behind it, shortest sessions first (contract order among signed-in)."""

    found: dict[str, list[Source]] = {}
    for source in sorted(sources.values(), key=lambda s: not s.login_stop):
        key = source.provider if source.login_stop else source.source_id
        found.setdefault(key, []).append(source)
    return found


def run_files(source: Source, evidence: Path) -> tuple[dict[str, str], list[str]]:
    """``{path: sha}`` of the good recorded files, and what is wrong with the rest.

    A bad copy is forgiven only when a later recorded run holds a good file of the same name."""

    good: dict[str, str] = {}
    held: dict[str, float] = {}  # name -> newest run with a good copy
    bad: list[tuple[str, float, str]] = []
    for manifest in (evidence / source.source_id).glob(f"*/{MANIFEST_NAME}"):
        when = manifest.stat().st_mtime
        try:
            listed = json.loads(manifest.read_bytes())["files"]
        except (OSError, ValueError, KeyError):
            bad.append((str(manifest), when, "UNREADABLE_MANIFEST"))
            continue
        for name, entry in listed.items():
            path = manifest.parent / name
            if not path.is_file():
                why = "REMOVED"
            elif sha256_file(path) != entry["sha256"]:
                why = "CHANGED"
            else:
                why = broken(path)
            if why:
                bad.append((name, when, f"{why} {path}"))
            else:
                good[path.as_posix()] = entry["sha256"]
                held[name] = max(when, held.get(name, 0.0))
    return good, [why for name, when, why in bad if held.get(name, 0.0) <= when]


def tree_files(
    captures: Path | None, folders: Sequence[str], seen: dict[str, int]
) -> tuple[dict[str, str], list[str]]:
    """The same for the provider folders of ``captures`` that a generation build reads.

    Those carry no manifest, so ``seen`` (path to size, kept in the session state) is what notices a
    file that has gone or shrunk since the session first read it."""

    good: dict[str, str] = {}
    bad: list[str] = []
    for folder in folders:
        if captures is None:
            continue
        base = captures / folder
        for name, size in seen.items():
            path = Path(name)
            if name.startswith(f"{base.as_posix()}/"):
                if not path.is_file():
                    bad.append(f"REMOVED {path}")
                elif path.stat().st_size < size:
                    bad.append(f"SHRANK {path}")
        for path in sorted(base.rglob("*")):
            if path.is_file():
                if why := broken(path):
                    bad.append(f"{why} {path}")
                else:
                    good[path.as_posix()] = sha256_file(path)
                    seen.setdefault(path.as_posix(), path.stat().st_size)
    return good, bad


def problems(
    source: Source,
    evidence: Path,
    cutoff: str,
    inventory: Mapping[str, Mapping[str, int]],
    allow: Sequence[str],
) -> tuple[dict[str, str], list[str]]:
    good, bad = run_files(source, evidence)
    bad += [
        f"{reason} {item.item_id} ({item.file}) {end}".rstrip()
        for item, reason, end in item_gaps(
            source, pins={}, evidence_root=evidence, cutoff=cutoff
        )
    ]
    bad += [
        f"{reason} {name} (the last release had it)"
        for name, reason in shortfalls(
            dict(inventory.get(source.source_id, {})), evidence / source.source_id
        )
        if f"{source.source_id}:{name}" not in allow
    ]
    return good, [f"{source.source_id}: {line}" for line in bad]


def recipe_build(config: Path, cutoff: str, steps: Sequence[str]) -> str:
    """Run the recipe's provider steps; the failure text, or ""."""

    # this checkout's packages, not whatever the interpreter has installed
    sources = [REPO, REPO / "tools", *sorted(REPO.glob("packages/*/src"))]
    env = os.environ | {
        "PYTHONPATH": os.pathsep.join(map(str, sources)),
        "PYTHONUTF8": "1",
    }
    done = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(REPO / "tools/release_cycle_recipe.py"),
            "--config",
            str(config),
            "--cutoff",
            cutoff,
            "--only",
            *steps,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    return (done.stderr or done.stdout)[-900:] if done.returncode else ""


def build(
    config: Mapping, cutoff: str, login: str, steps: Sequence[str], files: Mapping, run: Build
) -> str:
    """Build in a world of its own, so a bad capture never leaves outputs in the cycle's world.

    The folder is named for the captured bytes: a new download builds afresh."""

    digest = hashlib.sha256(json.dumps(sorted(files.items())).encode()).hexdigest()[:12]
    root = Path(config["world"]).parent / "capture-build" / f"{login}-{digest}"
    root.mkdir(parents=True, exist_ok=True)
    copy = {k: v for k, v in config.items() if k not in ("out", "run_config")}
    copy["world"] = (root / "world").as_posix()
    copy.setdefault("evidence_root", (Path(config["world"]).parent / "ev").as_posix())
    (root / "cycle.json").write_text(json.dumps(copy, indent=1), encoding="utf-8")
    return run(root / "cycle.json", cutoff, steps)


def fetch(source: Source, evidence: Path, cutoff: str, commands: Mapping) -> str:
    """Run the source's configured capture command into a new run folder and record it; with no
    command, say what a person captures and where.  A run folder already filled is only recorded."""

    base = evidence / source.source_id
    taken = sorted(base.glob(f"{cutoff}-*"))
    for run_dir in taken:
        if not (run_dir / MANIFEST_NAME).is_file() and any(run_dir.iterdir()):
            capture_refresh.record(run_dir, source)
            return ""
    out = base / f"{cutoff}-{len(taken) + 1}"
    empty = [d for d in taken if not any(d.iterdir())]
    out = empty[0] if empty else out
    command = commands.get(source.source_id)
    out.mkdir(parents=True, exist_ok=True)
    if not command:
        return f"CAPTURE {source.source_id} with {source.stage_tool} into {out}, then run again"
    argv = [a.replace("{out}", str(out)).replace("{cutoff}", cutoff) for a in command]
    done = subprocess.run(argv, check=False)  # noqa: S603 - the operator's own config
    if any(out.iterdir()):
        capture_refresh.record(out, source)
    return f"{source.source_id}: capture command exited {done.returncode}" if done.returncode else ""


def session(
    config: Mapping,
    cutoff: str,
    *,
    data_root: Path,
    contract: Path = CONTRACT,
    build_with: Build = recipe_build,
    window_state: Callable[[Source], str] = capture_refresh.cdp_window_state,
) -> int:
    inventory = json.loads(capture_required_list.check(data_root).read_bytes())
    sources = load_sources(contract, repo_root=REPO)
    world_parent = Path(config["world"]).parent
    evidence = Path(config.get("evidence_root") or world_parent / "ev")
    captures = Path(config["captures"]) if config.get("captures") else None
    commands = config.get("capture_commands", {})
    allow = config.get("capture_allow_missing", [])
    state_path = evidence / f"capture-session-{cutoff}.json"
    state = json.loads(state_path.read_bytes()) if state_path.is_file() else {}
    released = state.setdefault("released", {})
    seen = state.setdefault("seen", {})

    def save() -> None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=1), encoding="utf-8")

    def check(login: str, members: list[Source]) -> tuple[dict[str, str], list[str]]:
        folders = BUILDS.get(members[0].provider, ((), ()))[1]
        files, bad = tree_files(captures, folders, seen)
        for source in members:
            good, wrong = problems(source, evidence, cutoff, inventory, allow)
            files |= good
            bad += wrong
        return files, bad

    todo = []
    for login, members in logins(sources).items():
        if login in released:
            changed = [
                path
                for path, sha in released[login].items()
                if not Path(path).is_file() or sha256_file(Path(path)) != sha
            ]
            if changed:
                print(f"FAIL {login}: released files changed or removed: {changed[:5]}")
                return 1
            print(f"{login}: released earlier, {len(released[login])} file(s) unchanged")
        else:
            todo.append((login, members, *check(login, members)))

    save()
    unsigned = [
        f"  {login}: {', '.join(s.window_hosts)} (debug port {s.cdp_port})"
        for login, members, _, bad in todo
        for s in members[:1]
        if bad and s.transport == "BROWSER_SIGNED_IN" and window_state(s) != "OK"
    ]
    if unsigned:
        print("SIGN IN to all of these, then run again:", *unsigned, sep="\n")
        return 3

    kept = 0
    for login, members, files, bad in todo:
        if bad:
            notes = []
            for source in members:
                if any(line.startswith(f"{source.source_id}: ") for line in bad):
                    notes.append(fetch(source, evidence, cutoff, commands))
            files, bad = check(login, members)
            bad += [n for n in notes if n]
        steps = BUILDS.get(members[0].provider, ((), ()))[0]
        if not bad and steps and captures is not None:
            if failed := build(config, cutoff, login, steps, files, build_with):
                bad = [f"generation build {' '.join(steps)}: {failed}"]
        if bad:
            kept += 1
            print(f"KEEP {login} OPEN:", *bad[:40], sep="\n  ")
            continue
        released[login] = files
        save()
        print(f"RELEASE {login}: {len(files)} file(s) checked", flush=True)
    return 1 if kept else 0


def data_root_of(config: Mapping) -> Path:
    if config.get("data_root"):
        return Path(config["data_root"])
    previous = json.loads(Path(config["previous_run"]).read_bytes())
    return Path(previous["source_workspace"])


def run(config_path: Path, cutoff: str) -> int:
    config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    try:
        return session(config, cutoff, data_root=data_root_of(config))
    except (capture_required_list.GateError, OSError, KeyError, ValueError) as exc:
        print(f"release-capture: FAIL: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def needed(data_root: Path, contract: Path = CONTRACT) -> str:
    inventory = json.loads(capture_required_list.check(data_root).read_bytes())
    sources = load_sources(contract, repo_root=REPO)
    lines = []
    for login, members in logins(sources).items():
        sign_in = members[0].transport == "BROWSER_SIGNED_IN"
        hosts = sorted({h for s in members for h in s.window_hosts})
        lines.append(f"{login}{'  SIGN IN ' + ', '.join(hosts) if sign_in else ''}")
        for s in members:
            had = sum(1 for _ in inventory.get(s.source_id, {}))
            lines.append(f"  {s.source_id}: {had} file name(s) in the last release")
            lines += [
                f"    {i.item_id}  *{i.file}  {i.tool or 'EXPORT BY HAND'}"
                for i in s.items
            ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    cmd = commands.add_parser("list", help="every site and file needed, before any sign-in")
    cmd.add_argument("--data-root", type=Path, required=True)
    cmd = commands.add_parser("run", help="check, build and release each login")
    cmd.add_argument("--config", type=Path, required=True)
    cmd.add_argument("--cutoff", required=True)
    args = parser.parse_args(argv)
    if args.command == "run":
        return run(args.config, args.cutoff)
    try:
        print(needed(args.data_root))
    except capture_required_list.GateError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
