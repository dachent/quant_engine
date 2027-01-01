"""The capture step of the one command: what is needed, one sign-in, check and build per login, release.

    python tools/release_capture.py list --data-root <root>
    python tools/release_capture.py run --config <cycle.json> --cutoff <D>

``list`` prints every login, source, item and the last release's file count before anyone signs in.
``run`` asks for every sign-in at once, then runs each login's capture tools itself (the commands are
in the contract), sites in parallel, keeping the waiting sessions alive.  As each login finishes it
checks every file, builds that provider's generation in a throwaway world, and only then prints
``RELEASE <LOGIN>``.  Released logins are recorded with every file's hash;
a resume verifies them and fetches nothing.

Nothing here types, reads or stores a password, token or session header.

Exit code: 0 every login released; 1 a login must be kept open; 3 sign-ins are needed.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Callable, Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import xml.etree.ElementTree as ElementTree
import zipfile

from quant_engine.core import check_entry_interpreter

import capture_refresh
import release_capture_commands as capture_cmds
import capture_required_list
from capture_inventory import shortfalls
from capture_pipeline import (
    MANIFEST_NAME,
    Source,
    item_gaps,
    load_sources,
    sha256_file,
)
import release_cycle_recipe

REPO = Path(__file__).resolve().parents[1]
CONTRACT = REPO / "contracts" / "capture-sources-v1.json"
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
                    moved = f"_superseded/*/{path.relative_to(captures).as_posix()}"
                    if not any(captures.glob(moved)):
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

    try:
        release_cycle_recipe.run(config, cutoff, only=steps)
    except (OSError, ValueError, KeyError, ImportError) as exc:
        return f"{type(exc).__name__}: {str(exc)[-900:]}"
    return ""


def build(
    config: Mapping,
    cutoff: str,
    login: str,
    steps: Sequence[str],
    files: Mapping,
    run: Build,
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


def fetch(
    source: Source,
    evidence: Path,
    cutoff: str,
    spec: Mapping,
    config: Mapping,
    inventory: Mapping[str, int],
    runner: capture_cmds.Runner,
) -> str:
    """Run the source's commands into a new run folder, record it and put the files where the build
    reads them.  A run folder already filled but never recorded is only recorded."""

    base = evidence / source.source_id
    taken = sorted(base.glob(f"{cutoff}-*"))
    for run_dir in taken:
        if not (run_dir / MANIFEST_NAME).is_file() and any(run_dir.iterdir()):
            capture_refresh.record(run_dir, source)
            return ""
    empty = [d for d in taken if not any(d.iterdir())]
    out = empty[0] if empty else base / f"{cutoff}-{len(taken) + 1}"
    out.mkdir(parents=True, exist_ok=True)
    params = capture_cmds.Params(
        spec,
        config,
        cutoff,
        source.source_id,
        source.cdp_port,
        out,
        evidence,
        inventory,
    )
    note = capture_cmds.capture(params, runner)
    if any(out.iterdir()):
        capture_refresh.record(out, source)
        if not note and config.get("captures"):
            capture_cmds.place(params, Path(config["captures"]))
    return note


def keep_alive(
    waiting: Callable[[], list[Source]],
    stop: threading.Event,
    seconds: float,
    runner: capture_cmds.Runner,
) -> None:
    """Load each waiting signed-in page again now and then, so no session times out while others run."""

    while not stop.wait(seconds):
        for source in waiting():
            argv = [sys.executable, str(REPO / "tools" / "release_capture.py"), "touch"]
            argv += ["--port", str(source.cdp_port), "--hosts", *source.window_hosts]
            runner(argv, REPO)


def page_command(args: argparse.Namespace) -> int:  # pragma: no cover - live only
    """``record`` runs a page recorder, ``touch`` reloads a tab, on the owner's signed-in window."""

    from urllib.parse import urlsplit

    from capture_stages import recorders

    if args.command == "touch":
        page = recorders.attach_page(args.port, args.hosts)
        page.goto(page.url)
        return 0
    source = load_sources(CONTRACT, repo_root=REPO)[args.source]
    page = recorders.attach_page(args.port, source.window_hosts)
    if args.source == "john_hancock_nav":
        # the plan ids are in the signed-in tab's own address; they are never printed or kept
        recorders.record_john_hancock(page, urlsplit(page.url).query, args.out)
    else:
        recorders.record_composer(page, args.out)
    return 0


def session(
    config: Mapping,
    cutoff: str,
    *,
    data_root: Path,
    contract: Path = CONTRACT,
    build_with: Build = recipe_build,
    window_state: Callable[[Source], str] = capture_refresh.cdp_window_state,
    runner: capture_cmds.Runner = capture_cmds.run_process,
) -> int:
    inventory = json.loads(capture_required_list.check(data_root).read_bytes())
    sources = load_sources(contract, repo_root=REPO)
    # provider -> the recipe steps that build its generation and the capture folders they read
    spec = json.loads(contract.read_bytes())
    builds = spec["builds"]
    world_parent = Path(config["world"]).parent
    evidence = Path(config.get("evidence_root") or world_parent / "ev")
    captures = Path(config["captures"]) if config.get("captures") else None
    allow = config.get("capture_allow_missing", [])
    state_path = evidence / f"capture-session-{cutoff}.json"
    state = json.loads(state_path.read_bytes()) if state_path.is_file() else {}
    released = state.setdefault("released", {})
    seen = state.setdefault("seen", {})

    def save() -> None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(state, indent=1), encoding="utf-8")

    def check(login: str, members: list[Source]) -> tuple[dict[str, str], list[str]]:
        folders = builds.get(members[0].provider, {}).get("folders", ())
        files, bad = tree_files(captures, folders, seen)
        for folder in folders if captures else ():
            bad += capture_cmds.count_gaps(captures / folder)
        for source in members:
            good, wrong = problems(source, evidence, cutoff, inventory, allow)
            files |= good
            bad += wrong
            bad += capture_cmds.count_gaps(evidence / source.source_id)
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
            print(
                f"{login}: released earlier, {len(released[login])} file(s) unchanged"
            )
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
        print(*up_front(spec, config, evidence), sep="\n")
        return 3

    busy: set[str] = {login for login, _, _, bad in todo if bad}
    fetched: set[str] = set()

    def waiting() -> list[Source]:
        return [
            members[0]
            for login, members, _, _ in todo
            if login not in released
            and login not in busy
            and members[0].transport == "BROWSER_SIGNED_IN"
        ]

    def take(login: str, members: list[Source], bad: list[str]) -> list[str]:
        notes = []
        try:
            for source in members:  # one site at a time within a login
                if any(line.startswith(f"{source.source_id}: ") for line in bad):
                    had = inventory.get(source.source_id, {})
                    fetched.add(login)
                    notes.append(
                        fetch(source, evidence, cutoff, spec, config, had, runner)
                    )
        except (OSError, ValueError, KeyError) as exc:
            notes.append(f"{login}: capture failed: {type(exc).__name__}: {exc}")
        finally:
            busy.discard(login)
        return [n for n in notes if n]

    def compose(login: str, members: list[Source]) -> str:
        """The spec the build reads, from this login's captures; kept unless something was fetched."""

        step = builds.get(members[0].provider, {}).get("compose")
        if not step or captures is None:
            return ""
        out = step[step.index("--out") + 1].replace("{captures}/", "")
        out = out.replace("{cutoff8}", cutoff.replace("-", ""))
        if login not in fetched and any((captures / out).glob("*.json")):
            return ""
        first = members[0]
        work = evidence / first.source_id / f"{cutoff}-compose"
        params = capture_cmds.Params(
            spec, config, cutoff, first.source_id, first.cdp_port, work, evidence, {}
        )
        return capture_cmds.compose(params, step, runner)

    def settle(login: str, members: list[Source], notes: list[str]) -> int:
        files, bad = check(login, members)
        bad += notes
        if not bad:
            if failed := compose(login, members):
                bad = [failed]
            else:
                files, bad = check(login, members)
        steps = builds.get(members[0].provider, {}).get("steps", ())
        if not bad and steps and captures is not None:
            if failed := build(config, cutoff, login, steps, files, build_with):
                bad = [f"generation build {' '.join(steps)}: {failed}"]
        if bad:
            save()
            print(f"KEEP {login} OPEN:", *bad[:40], sep="\n  ")
            return 1
        released[login] = files
        save()
        print(f"RELEASE {login}: {len(files)} file(s) checked", flush=True)
        return 0

    stop = threading.Event()
    beat = threading.Thread(
        target=keep_alive,
        args=(
            waiting,
            stop,
            float(config.get("capture_keepalive_seconds", 240)),
            runner,
        ),
        daemon=True,
    )
    beat.start()
    kept = 0
    try:
        with ThreadPoolExecutor(max_workers=max(len(todo), 1)) as pool:
            jobs = {
                pool.submit(take, login, members, bad): (login, members)
                for login, members, _, bad in todo
            }
            for job in as_completed(jobs):  # builds run one at a time, here
                kept += settle(*jobs[job], job.result())
    finally:
        stop.set()
        beat.join()
    for line in capture_cmds.warnings(evidence, captures):
        print(f"WARNING {line}")
    return 1 if kept else 0


def up_front(spec: Mapping, config: Mapping, evidence: Path) -> list[str]:
    """What the command cannot get by itself."""

    lines = [
        f"OWNER EXPORT {source}: put {pattern} into {(evidence / 'owner' / source).as_posix()}"
        for source, patterns in spec.get("owner_files", {}).items()
        for pattern in patterns
    ]
    if not config.get("tt_tokens_file") and not os.environ.get("TT_PUBLIC_TOKEN"):
        lines.append(
            "NEEDED tt_qsi_series: tt_tokens_file in the config (a file outside git)"
        )
    return lines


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
    spec = json.loads(contract.read_bytes())
    lines += up_front(spec, {}, Path("<evidence>"))
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    cmd = commands.add_parser(
        "list", help="every site and file needed, before any sign-in"
    )
    cmd.add_argument("--data-root", type=Path, required=True)
    cmd = commands.add_parser("run", help="check, build and release each login")
    cmd.add_argument("--config", type=Path, required=True)
    cmd.add_argument("--cutoff", required=True)
    cmd = commands.add_parser("record", help="page recorder on a signed-in window")
    cmd.add_argument("--source", required=True)
    cmd.add_argument("--port", type=int, required=True)
    cmd.add_argument("--out", type=Path, required=True)
    cmd = commands.add_parser("touch", help="keep a signed-in session alive")
    cmd.add_argument("--port", type=int, required=True)
    cmd.add_argument("--hosts", nargs="+", required=True)
    args = parser.parse_args(argv)
    refused = check_entry_interpreter("the capture step", "release-capture")
    if refused is not None:
        return refused
    if args.command in ("record", "touch"):
        return page_command(args)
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
