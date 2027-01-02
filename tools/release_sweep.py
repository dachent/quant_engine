"""Remove a finished run's working files, and the runs it superseded.

A run folder is a folder with ``.run.json``.  Nothing outside one is ever deleted, a run marked
``keep`` or class ``evidence`` is never touched, and junctions and symlinks are removed as links,
never followed.

What stays after a publish is what the next cycle or an audit cannot get back from the data root:
the run's records (state, logs, top-level and production JSON; ``restore-previous`` needs the
production spec), login-data files the release archive withheld with no governed copy, and the
folders any run's ``har-root.txt`` names, with the notes themselves.  Everything else is in the release archive
(``release_archive.predecessor_run`` writes the inputs back) or is recalculated.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping
import ctypes
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import time
from typing import Any

from quant_engine.core import process_alive

import release_archive

MARKER = ".run.json"
STATE = "release-driver-state.json"
RECORDS = frozenset({".json", ".log", ".txt", ".md"})
# sign-in captures and owner downloads: kept until a release of their cutoff is published
CAPTURES = frozenset({"ev", "captures", "downloads"})
IDLE_SECONDS = 24 * 3600
GIB = 1024**3


def _long(path: Path | str) -> str:
    text = os.path.abspath(path)
    if os.name == "nt" and not text.startswith("\\\\?\\"):
        return "\\\\?\\" + text
    return text


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(path)).removeprefix("\\\\?\\")


def _under(path: str, roots: Iterable[str]) -> bool:
    return any(path == r or path.startswith(r + os.sep) for r in roots)


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & 0x400
    )


def run_folder(path: Path) -> Path | None:
    for parent in (path, *path.parents):
        if (parent / MARKER).is_file():
            return parent
    return None


def not_a_run(run: Path) -> bool:
    """A folder the machine sweeper stamped ``legacy``, or one that holds run folders.

    ``scratch/<project>`` itself carries such a marker; taking it for a run would reach every run."""

    try:
        marker = json.loads((run / MARKER).read_text(encoding="utf-8-sig"))
        if marker.get("owner") == "legacy":
            return True
        with os.scandir(run) as scan:
            return any(
                os.path.isfile(os.path.join(entry.path, MARKER))
                for entry in scan
                if entry.is_dir(follow_symlinks=False)
            )
    except (OSError, ValueError, AttributeError):
        return True


def protected(run: Path) -> bool:
    """keep, evidence, not a run, or a marker that cannot be read."""

    try:
        marker = json.loads((run / MARKER).read_text(encoding="utf-8-sig"))
        if marker.get("keep") or marker.get("class") == "evidence":
            return True
    except (OSError, ValueError, AttributeError):
        return True
    return not_a_run(run)


def _walk(root: Path) -> Iterator[tuple[str, os.stat_result]]:
    """(path, lstat) of everything under root; a link is yielded and not entered."""

    stack = [_long(root)]
    while stack:
        with os.scandir(stack.pop()) as scan:
            entries = list(scan)
        for entry in entries:
            info = os.lstat(entry.path)
            yield entry.path, info
            if stat.S_ISDIR(info.st_mode) and not _is_link(info):
                stack.append(entry.path)


def _disk_size(path: str, info: os.stat_result) -> int:
    if os.name != "nt":
        return int(getattr(info, "st_blocks", 0)) * 512
    high = ctypes.c_ulong()
    low = ctypes.windll.kernel32.GetCompressedFileSizeW(path, ctypes.byref(high))
    if low == 0xFFFFFFFF and ctypes.get_last_error():
        return info.st_size
    return int((high.value << 32) + low)


def _unlink(path: str, info: os.stat_result) -> None:
    remove = os.rmdir if stat.S_ISDIR(info.st_mode) else os.unlink
    try:
        remove(path)
    except PermissionError:  # a sealed cache file
        if _is_link(info):  # chmod would reach through to the target
            raise
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        remove(path)


def delete_tree(root: Path, keep: Callable[[str], bool]) -> tuple[int, int, list[str]]:
    """Delete under a run folder what ``keep`` does not claim: (bytes freed, kept files, errors).

    A hard-linked file frees bytes only when its last link goes."""

    if run_folder(root) is None:
        raise ValueError(f"not inside a run folder: {root}")
    freed = kept = 0
    errors: list[str] = []
    folders: list[tuple[str, os.stat_result]] = []
    spared: list[str] = []
    for path, info in _walk(root):
        here = _norm(path)
        if _under(here, spared):
            continue
        name = os.path.basename(path)
        if stat.S_ISDIR(info.st_mode) and not _is_link(info):
            marked = os.path.isfile(os.path.join(path, MARKER))
            if keep(here) or (marked and protected(Path(path))):
                spared.append(here)
                kept += 1
            else:
                folders.append((path, info))
            continue
        if name == MARKER or keep(here):
            kept += 1
            continue
        try:
            size = 0
            if not _is_link(info):
                full = os.stat(path, follow_symlinks=False)
                size = _disk_size(path, full) if full.st_nlink == 1 else 0
            _unlink(path, info)
            freed += size
        except OSError as exc:
            errors.append(f"{path}: {exc.strerror}")
    for path, info in reversed(folders):
        try:
            if not os.listdir(path):
                _unlink(path, info)
        except OSError as exc:
            errors.append(f"{path}: {exc.strerror}")
    return freed, kept, errors


def _report(run: Path, result: tuple[int, int, list[str]]) -> int:
    freed, kept, errors = result
    print(
        f"sweep: {run}: freed {freed} bytes ({freed / GIB:.2f} GB), kept {kept} item(s)",
        flush=True,
    )
    for line in errors[:10]:
        print(f"sweep: WARNING not removed: {line}", flush=True)
    return freed


def _drop_empty(run: Path) -> None:
    if os.listdir(run) == [MARKER]:
        (run / MARKER).unlink()
        run.rmdir()


# ------------------------------------------------------------------------------- what stays


def _published(archive_root: Path) -> tuple[Mapping[str, Any], str, float] | None:
    """The latest archive's manifest, its cache-store key and when it was made."""

    try:
        archive = release_archive.latest(archive_root)
        content = (archive / release_archive.MANIFEST).read_bytes()
        manifest = json.loads(content)
        made = datetime.fromisoformat(manifest["created_at"]).timestamp()
    except (release_archive.ArchiveError, OSError, ValueError, KeyError):
        return None
    return manifest, hashlib.sha256(content).hexdigest()[:16], made


def _withheld(manifest: Mapping[str, Any]) -> list[str]:
    """Original places of login-data files that exist nowhere but there."""

    found = []
    for entry in manifest.get("inputs", []):
        if entry.get("withheld") and "governed" not in entry:
            label, _, rel = entry["path"].partition("/")
            source = Path(manifest["sources"][label])
            found.append(_norm(source / rel if rel else source))
    return found


HAR_NOTE = "har-root.txt"


def _har_roots(run: Path) -> list[str]:
    """The folders any run beside ``run`` names: a later cycle reads an earlier run's HARs."""

    found = []
    for other in sorted(run.parent.iterdir()):
        if not (other / MARKER).is_file() or _is_link(os.lstat(other)):
            continue
        for path, _info in _walk(other):
            if os.path.basename(path) == HAR_NOTE:
                with open(path, encoding="utf-8") as handle:
                    if text := handle.read().strip():
                        found.append(_norm(text))
    return found


def keeper(
    run: Path, cycles: Iterable[Path], held: Iterable[str]
) -> Callable[[str], bool]:
    """``held`` trees stay; so do checkouts and the records of each cycle."""

    trees = list(held)
    levels = {_norm(run)}
    logs = []
    for cycle in cycles:
        levels |= {
            _norm(p) for p in (cycle, *cycle.parents) if _under(_norm(p), [_norm(run)])
        }
        levels.add(_norm(cycle / "production"))
        logs.append(_norm(cycle / "logs"))

    def keep(path: str) -> bool:
        if _under(path, trees) or _under(path, logs):
            return True
        if os.path.isdir(path):
            return os.path.exists(os.path.join(path, ".git"))
        if os.path.basename(path) == HAR_NOTE:
            return True
        suffix = os.path.splitext(path)[1].lower()
        return os.path.dirname(path) in levels and suffix in RECORDS

    return keep


# ------------------------------------------------------------------------------- this run


def sweep_stage(values: Mapping[str, str], cycle: Path) -> None:
    """The release driver's last stage: the run that just passed."""

    rehearsal = values.get("rehearsal_root")
    if values.get("ceremony") == "replica-only":
        if not rehearsal:
            print("sweep: nothing removed: a replica-only run without rehearsal_root")
            return
        target = Path(rehearsal)
    else:
        target = run_folder(cycle) or cycle
    run = run_folder(target)
    if run is None:
        print(f"sweep: nothing removed: {target} is not in a run folder (.run.json)")
        return
    if protected(run):
        print(f"sweep: nothing removed: {run} is marked keep or evidence")
        return
    data = values.get("source_workspace")
    if data and (
        _under(_norm(target), [_norm(data)]) or _under(_norm(data), [_norm(target)])
    ):
        raise ValueError(f"sweep refused: {target} overlaps the data root {data}")
    everything = list(_walk(target))
    held = _har_roots(run)
    published = None
    if rehearsal:
        # a rehearsal's captures may be their only copy: a later publish retires them
        held += [_norm(target / name) for name in CAPTURES]
        if "capture_evidence_root" in values:
            held.append(_norm(values["capture_evidence_root"]))
    else:
        published = _published(Path(str(data)) / "evidence" / "release-archives")
        if published is None:
            print("sweep: nothing removed: no verified release archive")
            return
        held += _withheld(published[0])
    # another cycle in this run that is running, waiting to publish or newer than the release
    busy = []
    for path, _info in everything:
        other = Path(path).parent
        if os.path.basename(path) != STATE or _norm(other) == _norm(cycle):
            continue
        try:
            state = _state_of(other)
            newer = published is not None and _open(other, state, published)
            if (
                _running(state)
                or _waiting(state, published)
                or (newer and time.time() - _newest(other) < IDLE_SECONDS)
            ):
                busy.append(_norm(other))
        except (OSError, ValueError):
            busy.append(_norm(other))
    if busy:
        print(f"sweep: left other cycle(s) of this run: {', '.join(busy)}")
        held += busy
        held += [
            _norm(p)
            for p, info in everything
            if stat.S_ISDIR(info.st_mode) and os.path.basename(p) in CAPTURES
        ]
    _report(target, delete_tree(target, keeper(target, [cycle], held)))
    # the release just published supersedes earlier runs; never the checkout running this
    sweep_others(
        values, cycle, [values[k] for k in ("repo_root", "python") if k in values]
    )


# ------------------------------------------------------------------------------- other runs


def process_lines() -> list[str] | None:
    """Every other process's program and command line; None when they cannot be listed."""

    if os.name != "nt":
        found = []
        for entry in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                if entry.parent.name != str(os.getpid()):
                    found.append(
                        entry.read_bytes()
                        .replace(b"\0", b" ")
                        .decode("utf-8", "replace")
                    )
            except OSError:
                continue
        return found or None
    script = (
        "Get-CimInstance Win32_Process | Where-Object ProcessId -ne "
        f'{os.getpid()} | ForEach-Object {{ "$($_.ExecutablePath) $($_.CommandLine)" }}'
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    return done.stdout.splitlines() if done.returncode == 0 and done.stdout else None


def _git(checkout: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(checkout), *args], capture_output=True, text=True, check=False
    )


def unsafe_checkout(checkout: Path) -> str | None:
    """Why this checkout holds work that would be lost; None when clean and merged."""

    status = _git(checkout, "status", "--porcelain")
    if status.returncode or status.stdout.strip():
        return "uncommitted changes"
    if _git(checkout, "merge-base", "--is-ancestor", "HEAD", "origin/main").returncode:
        return "commits not on origin/main"
    if (checkout / ".git").is_dir():  # a clone: its branches and stashes go with it
        for args in (
            ("log", "--branches", "--not", "--remotes", "-1", "--oneline"),
            ("stash", "list"),
        ):
            done = _git(checkout, *args)
            if done.returncode or done.stdout.strip():
                return "unpushed branches or stashes"
        listed = _git(checkout, "worktree", "list", "--porcelain")
        run = _norm(run_folder(checkout) or checkout)
        if listed.returncode or any(
            line.startswith("worktree ") and not _under(_norm(line[9:]), [run])
            for line in listed.stdout.splitlines()
        ):
            return "has worktrees outside the run"
    return None


def _state_of(cycle: Path) -> dict[str, Any]:
    return dict(json.loads((cycle / STATE).read_bytes()).get("stages", {}))


def _seconds(record: Mapping[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(record["finished_at"])).timestamp()
    except (KeyError, ValueError):
        return float("inf")


def _running(state: Mapping[str, Any]) -> bool:
    return any(
        record.get("status") == "running"
        and process_alive(int(record.get("pid", 0)), record.get("process_started"))
        for record in state.values()
    )


def _waiting(
    state: Mapping[str, Any], published: tuple[Mapping[str, Any], str, float] | None
) -> bool:
    """A dry run that has not committed and is newer than the latest publish."""

    if state.get("commit", {}).get("status") == "ok":
        return False
    return any(
        state.get(stage, {}).get("status") == "ok"
        and (published is None or _seconds(state[stage]) >= published[2])
        for stage in ("dry-run", "lane-real")
    )


def _newest(folder: Path) -> float:
    return max(
        os.lstat(path).st_mtime
        for path, info in _walk(folder)
        if not stat.S_ISDIR(info.st_mode)
    )


def _open(
    cycle: Path,
    state: Mapping[str, Any],
    published: tuple[Mapping[str, Any], str, float] | None,
) -> bool:
    """Uncommitted and written since the latest publish, so nothing supersedes it."""

    return state.get("commit", {}).get("status") != "ok" and (
        published is None or _newest(cycle) >= published[2]
    )


def _other_run(
    run: Path,
    *,
    published: tuple[Mapping[str, Any], str, float] | None,
    named: list[str],
    processes: list[str],
    now: float,
) -> str | None:
    """Sweep one other run folder; the reason it was left alone, or None when swept."""

    if protected(run):
        return "keep or evidence"
    here = _norm(run)
    if any(_under(n, [here]) for n in named):
        return "the current run names a path in it"
    sources = [
        _norm(s)
        for s in (published[0].get("sources", {}).values() if published else [])
        if _under(_norm(s), [here])
    ]
    if any(os.path.isdir(s) for s in sources):
        return "holds the live release's inputs (the next cycle's predecessor)"
    needle = here.replace("\\", "/")
    if any(needle in os.path.normcase(line).replace("\\", "/") for line in processes):
        return "a process is using it"
    everything = list(_walk(run))
    files = [path for path, info in everything if not stat.S_ISDIR(info.st_mode)]
    cycles = [Path(p).parent for p in files if os.path.basename(p) == STATE]
    if not cycles:
        return "not a quant-engine run"
    states = [_state_of(cycle) for cycle in cycles]
    if any(_running(state) for state in states):
        return "a stage is running"
    committed = False
    for cycle, state in zip(cycles, states):
        if state.get("commit", {}).get("status") == "ok":
            committed = True
            if not (cycle / "release-archive.json").is_file():
                return "committed but not archived"
        elif _waiting(state, published):
            return "a dry run is waiting to publish"
    newer = [c for c, st in zip(cycles, states) if _open(c, st, published)]
    unfinished = newer or not committed
    if unfinished:
        latest = max(_newest(c) for c in (newer if committed else [run]))
        if now - latest < IDLE_SECONDS:
            return "written to in the last 24 hours"
    checkouts = [
        Path(p).parent for p, _info in everything if os.path.basename(p) == ".git"
    ]
    for checkout in checkouts:
        if why := unsafe_checkout(checkout):
            return f"{checkout}: {why}"
    try:  # Windows refuses to rename a folder some process holds open
        aside = run.with_name(run.name + ".sweeping")
        os.rename(run, aside)
        os.rename(aside, run)
    except OSError:
        return "a process is using it"

    held = _har_roots(run) + (_withheld(published[0]) if published else [])
    held += sources
    of_newer = [_norm(c) for c in newer]
    cutoffs = [
        str(json.loads(Path(p).read_bytes()).get("cutoff") or "")
        for p in files
        if os.path.basename(p) == "cycle-owned-outputs.json"
        and (not of_newer or _under(_norm(p), of_newer))
    ]
    live_cutoff = str(published[0].get("cutoff", "")) if published else ""
    newest = max(cutoffs, default="")
    if unfinished and not (newest and newest <= live_cutoff):
        held += [
            _norm(p)
            for p, info in everything
            if stat.S_ISDIR(info.st_mode) and os.path.basename(p) in CAPTURES
        ]
    commons = []
    for checkout in checkouts:
        done = _git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if (checkout / ".git").is_file() and not done.returncode:
            commons.append(done.stdout.strip())
    if committed or any(_under(h, [here]) and os.path.exists(h) for h in held):
        keep_records = keeper(run, cycles, held)
    else:
        keep_records = None

    def keep(path: str) -> bool:
        # the checkouts were proved clean and merged, so they go too
        if os.path.isdir(path) and os.path.exists(os.path.join(path, ".git")):
            return False
        if os.path.basename(path) == HAR_NOTE:
            return True
        return keep_records is not None and keep_records(path)

    result = delete_tree(run, keep)
    _report(run, result)
    if keep_records is None:
        _drop_empty(run)
    for common in commons:
        subprocess.run(["git", "--git-dir", common, "worktree", "prune"], check=False)
    return None


def sweep_others(
    values: Mapping[str, str],
    cycle: Path,
    named: Iterable[str],
    *,
    processes: Callable[[], list[str] | None] = process_lines,
    now: float | None = None,
) -> None:
    """Finished and superseded runs beside this one, and superseded copies in the cache store.

    ``named`` are the paths the current run config names: a run holding one is in use."""

    current = run_folder(cycle)
    # a rehearsal writes only under its own folder
    if current is None or not_a_run(current) or values.get("rehearsal_root"):
        return
    data = values.get("source_workspace")
    published = (
        _published(Path(data) / "evidence" / "release-archives") if data else None
    )
    store = Path(values.get("retained_cache_store") or current.parent / "cache-store")
    runs = [
        p
        for p in sorted(current.parent.iterdir())
        if _norm(p) != _norm(current)
        and (p / MARKER).is_file()
        and not _is_link(os.lstat(p))
    ]
    stale = [
        p
        for p in (sorted(store.iterdir()) if store.is_dir() else [])
        if published
        and p.name != published[1]
        and (p / MARKER).is_file()
        and not protected(p)
    ]
    if not runs and not stale:
        return
    lines = processes()
    if lines is None:
        print("sweep: other runs left alone: processes cannot be listed")
        return
    for entry in stale:
        _report(entry, delete_tree(entry, lambda _path: False))
        _drop_empty(entry)
    paths = [_norm(n) for n in [*named, str(cycle)]]
    for run in runs:
        try:
            why = _other_run(
                run,
                published=published,
                named=paths,
                processes=lines,
                now=time.time() if now is None else now,
            )
        except (OSError, ValueError) as exc:
            why = f"unreadable: {exc}"
        if why and why != "not a quant-engine run":
            print(f"sweep: left {run}: {why}")
