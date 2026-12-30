"""Hash-bound verification receipts with a recorded read-set (#883 1b, #885).

A verifier is a deterministic function of its code and the bytes it reads. This
module runs a verifier once under an audit-hook recorder that sees every file it
opens, every directory it lists and every path it probes, then stores a receipt:
the verifier's result plus the digest of everything it read. A later call with the
same key (verifier name, spec identity, tool identity, state root, working
directory, selected environment) re-hashes the recorded read-set and, only if every
digest, listing, probe and written file is unchanged, returns the stored result
instead of re-running the verifier.

The read-set is recorded, not hand-written, and the recorder fails closed. A
recording is *incomplete* (the verifier still runs and its result is still
returned, but nothing is stored, so the next call runs it live again) when it saw
a child process, a socket, ``sqlite3``/``mmap``, a descriptor-based open or listing,
an input that changed (or appeared) while the verifier was running, or when the
interpreter is not the supported one. The first verification of any key is
always a full run.

What the recorder cannot see, and the repository must not do inside a wrapped
verifier: reads through a descriptor opened before the call, ``dir_fd``-relative
paths (a test asserts the source tree has none). Receipts are tamper-evident, not
forgery-proof (the same property as the replay receipts they sit beside). They
never cover the freshness gate, fact admission or pointer snapshots: only callers
that wrap a pure function of files do.

``QE_VERIFICATION_RECEIPTS``: unset keeps receipts in this process only (in-process
verify-once); ``persist`` also stores and reads them beside the state root so
separate processes (preflight, dry-run, commit, post-release-verify) reuse them;
``refresh`` is ``persist`` that always runs live and raises if a still-valid stored
receipt for the same key disagrees (the weekly off-path full re-run); ``off``
always runs live.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ProcessPoolExecutor, ThreadPoolExecutor
import contextlib
import contextvars
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import pickle
import platform
import subprocess
import re
import shlex
import shutil
import stat as stat_module
import sys
import threading
from typing import Any, TypeVar, cast

from quant_engine.core import stage_timing

RECEIPT_SCHEMA = 4
MODE_ENV = "QE_VERIFICATION_RECEIPTS"
TIMING_LOG_ENV = "QE_STAGE_TIMING_LOG"
# Read-only entry points (plan, status) must not write: they turn persistence off.
PERSIST: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "verification_receipt_persist", default=True
)
RECEIPT_DIRECTORY = "verification-receipts"
SUPPORTED_PYTHON = (3, 11)

_REAL_OPEN = os.open
_REAL_STAT = os.stat
_REAL_LSTAT = os.lstat
_REAL_PATH_PROBES = {
    name: getattr(os.path, name)
    for name in ("exists", "isfile", "isdir", "islink", "lexists")
    if hasattr(os.path, name)
}

T = TypeVar("T")

_INCOMPLETE_EVENTS = frozenset(
    {
        "subprocess.Popen",
        "os.system",
        "os.exec",
        "os.posix_spawn",
        "os.spawn",
        "os.fork",
        "os.forkpty",
        "_winapi.CreateProcess",
        "socket.connect",
        "socket.bind",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.__new__",
        "sqlite3.connect",
        "mmap.__new__",
        "os.readlink",  # link targets are recorded by _probe(); a raw call is not
    }
)

_BENIGN_DLLS = frozenset({"kernel32", "user32", "tzres.dll"})
# PATH decides which program ``file_reader_child`` stands for
_ENV_NAMES = ("TZ", "PYTHONUTF8", "PYTHONHASHSEED", "HOME", "USERPROFILE", "PATH")


_PINNED_GIT_SHOW = re.compile(r"[0-9a-f]{40}:[^\s:]+")


def allowed_child_command(command: object) -> bool:
    """Read-only children whose output is a function of state already in the key:
    ``git [-C dir] show <40-hex commit>:<path>`` (content-addressed by an immutable
    commit id), ``git [-C dir] rev-parse --show-toplevel HEAD^{commit}`` and
    ``git [-C dir] rev-parse HEAD^{tree}`` (repository HEAD is part of the key) and ``cmd /c ver`` (Windows version, part of the key)."""

    if isinstance(command, str):
        try:
            command = shlex.split(command, posix=False)
        except ValueError:
            return False
    if not (
        isinstance(command, (list, tuple)) and all(isinstance(c, str) for c in command)
    ):
        return False
    tokens = [str(c).strip('"') for c in command]
    program = os.path.basename(tokens[0]).lower() if tokens else ""
    if program in {"cmd", "cmd.exe"}:
        return [t.lower() for t in tokens[1:]] == ["/c", "ver"]
    if program not in {"git", "git.exe"}:
        return False
    rest = tokens[1:]
    if len(rest) >= 2 and rest[0] == "-C":
        rest = rest[2:]
    if len(rest) == 2 and rest[0] == "show":
        return _PINNED_GIT_SHOW.fullmatch(rest[1]) is not None
    return rest in (
        ["rev-parse", "--show-toplevel", "HEAD^{commit}"],
        ["rev-parse", "HEAD^{tree}"],
    )


def _child_tokens(command: object) -> list[str]:
    if isinstance(command, str):
        try:
            command = shlex.split(command, posix=False)
        except ValueError:
            return []
    if not isinstance(command, (list, tuple)):
        return []
    return [str(item).strip('"') for item in command]


def file_reader_child(command: object) -> list[str] | None:
    """What ``pdftotext -layout|-raw <file> -`` depends on: the program and the file
    (``pdftotext -v`` prints its version: the program alone).

    It prints the text of one named file and writes nothing, so those two files, hashed like
    any other input, cover it. ``None`` for every other command."""

    tokens = _child_tokens(command)
    if tokens == ["pdftotext", "-v"]:
        program = shutil.which(tokens[0])
        return None if program is None else [program]
    if (
        len(tokens) != 4
        or tokens[0] != "pdftotext"
        or tokens[1] not in {"-layout", "-raw"}
        or tokens[2].startswith("-")
        or tokens[3] != "-"
    ):
        return None
    program = shutil.which(tokens[0])
    return None if program is None else [program, tokens[2]]


class VerificationReceiptMismatch(RuntimeError):
    """A live re-run disagrees with the stored receipt for the same key."""


def _norm(path: object) -> str | None:
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path:
        return None
    return os.path.abspath(path)


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def _sha(value: object) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _file_digest(path: str) -> str | None:
    try:
        digest = hashlib.sha256()
        size = 0
        with open(path, "rb") as handle:
            while block := handle.read(1 << 20):
                digest.update(block)
                size += len(block)
        stage_timing.note_hash(size)
        return digest.hexdigest()
    except OSError:
        return None


def _probe(path: str) -> list[object]:
    """Existence, kind, size and (for links) the target of ``path``; no mtime."""

    try:
        info = _REAL_LSTAT(path)
    except OSError:
        return ["missing"]
    if stat_module.S_ISLNK(info.st_mode):
        try:
            target: str | None = os.readlink(path)
        except OSError:
            target = None
        try:
            resolved = _REAL_STAT(path)
            tail: list[object] = [
                "dir" if stat_module.S_ISDIR(resolved.st_mode) else resolved.st_size
            ]
        except OSError:
            tail = ["dangling"]
        return ["link", target, *tail]
    if stat_module.S_ISDIR(info.st_mode):
        return ["dir"]
    if stat_module.S_ISREG(info.st_mode):
        return ["file", info.st_size]
    return ["other"]


def _listing_digest(path: str) -> str | None:
    """Names and entry types of a directory (a type swap changes the digest)."""

    try:
        with os.scandir(path) as entries:
            rows = sorted(
                (
                    entry.name,
                    "link"
                    if entry.is_symlink()
                    else "dir"
                    if entry.is_dir(follow_symlinks=False)
                    else "file",
                )
                for entry in entries
            )
        return _sha(rows)
    except OSError:
        return None


def _tree_fingerprint(path: str) -> list[object]:
    """(relative path, size, mtime) of every file under ``path`` (cheap, no content)."""

    rows: list[object] = []
    for directory, names, files in os.walk(path):
        names.sort()
        for name in sorted(files):
            full = os.path.join(directory, name)
            try:
                info = _REAL_STAT(full)
            except OSError:
                rows.append([os.path.relpath(full, path), None])
                continue
            rows.append([os.path.relpath(full, path), info.st_size, info.st_mtime_ns])
    return rows


def _tree_digest(path: str) -> str | None:
    """Content digest of a whole tree: relative paths and file digests, sorted."""

    if not os.path.isdir(path):
        return None
    files: list[str] = []
    for directory, names, names_files in os.walk(path):
        names.sort()
        files.extend(os.path.join(directory, name) for name in sorted(names_files))
    with _hash_pool() as pool:
        digests = list(pool.map(_file_digest, files))
    return _sha(
        [[os.path.relpath(f, path), d] for f, d in zip(files, digests, strict=True)]
    )


def _child_matches(question: str) -> list[str]:
    """The answer to ``question`` (``<directory>/*/<name>``), sorted."""

    directory, name = question.split(os.sep + "*" + os.sep)
    return sorted(str(path) for path in Path(directory).glob(f"*/{name}"))


def child_matches(directory: Path, name: str) -> list[Path]:
    """``sorted(directory.glob("*/<name>"))``, recorded as that question.

    A plain glob makes the whole directory listing an input, so any unrelated new file in it
    discards the check. Here the input is which children hold ``name``, and nothing else."""

    if not name or name in {".", ".."} or any(c in name for c in "*?[]/\\"):
        raise ValueError("child_matches takes one literal file name")
    root = _norm(directory)
    if root is None:
        raise ValueError("child_matches takes a directory path")
    question = os.path.join(root, "*", name)
    with _bookkeeping():
        answer = _child_matches(question)
        for recorder in tuple(_active):
            with recorder.lock:
                if recorder.matches.setdefault(question, answer) != answer:
                    recorder.incomplete.append(f"answer changed: {question}")
    return [Path(path) for path in answer]


class _Recorder:
    """Everything one verifier run touched, observed at the moment it touched it."""

    def __init__(self) -> None:
        self.reads: dict[str, tuple[int, int] | None] = {}
        self.writes: set[str] = set()
        self.listings: dict[str, str | None] = {}
        self.probes: dict[str, list[object]] = {}
        self.incomplete: list[str] = []
        self.trees: dict[str, list[object]] = {}
        self.matches: dict[str, list[str]] = {}  # child_matches: question -> answer
        self.allowed_spawns = 0
        self.lock = threading.Lock()

    def flag(self, reason: str) -> None:
        with self.lock:
            self.incomplete.append(reason)

    def on_event(self, event: str, args: tuple[object, ...]) -> None:
        if (
            event == "subprocess.Popen"
            and len(args) > 1
            and allowed_child_command(args[1])
        ):
            self.allowed_spawns += 1  # its CreateProcess/exec event follows
            return
        if event == "subprocess.Popen" and len(args) > 1:
            files = file_reader_child(args[1])
            # a relative name resolves in the child's directory, which may not be ours
            if files is not None and all(os.path.isabs(name) for name in files):
                for name in files:
                    self._note_read(os.path.abspath(name))
                self.allowed_spawns += 1
                return
        if (
            event == "_winapi.CreateProcess"
            and getattr(_own_workers, "starting", False)
            and args
            and args[0] in {sys.executable, getattr(sys, "_base_executable", None)}
        ):
            # Python 3.11 passes the command line to this event as garbage, so the worker is
            # known by its program and by the one call, on this thread, that may start it.
            return  # a worker of ``submit_recorded``: it records and hands back its own reads
        if event in {"_winapi.CreateProcess", "os.posix_spawn", "os.exec"} and (
            self.allowed_spawns > 0
        ):
            self.allowed_spawns -= 1
            return
        if event == "ctypes.dlopen" and args and args[0] in _BENIGN_DLLS:
            return  # handle-based opens (trees declared via read_tree); timezone lookups
        if event == "ctypes.dlopen":
            self.flag(event)
            return
        if event == "quant_engine.read_tree" and args:
            path = _norm(args[0])
            if path is not None:
                with self.lock:
                    if path not in self.trees:
                        self.trees[path] = _tree_fingerprint(path)
            return
        if event == "os.posix_spawn" and len(args) > 1:
            return self.flag(event)
        if event == "subprocess.Popen" and len(args) > 1:
            self.flag(f"{event} {str(args[1])[:120]}")  # name what stops the reuse
            return
        if event in _INCOMPLETE_EVENTS:
            self.flag(event)
            return
        if event == "open" and args:
            if isinstance(args[0], int):
                return  # a descriptor from os.open (recorded by path) or a declared tree
            path = _norm(args[0])
            if path is None:
                return
            flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
            writing = bool(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC))
            reading = (flags & 3) != os.O_WRONLY
            with self.lock:
                if writing:
                    self.writes.add(path)
                if reading:
                    self._note_read(path)
        elif event in {"os.listdir", "os.scandir"} and args:
            if isinstance(args[0], int):
                self.flag("listing-by-descriptor")
                return
            path = _norm(args[0]) if args[0] is not None else _norm(".")
            if path is not None:
                with self.lock:
                    if path not in self.listings:
                        self.listings[path] = _listing_digest(path)

    def _note_read(self, path: str) -> None:
        if path in self.reads:
            return
        try:
            info = _REAL_STAT(path)
            self.reads[path] = (info.st_size, info.st_mtime_ns)
        except OSError:
            self.reads[path] = None
            self.probes.setdefault(path, ["missing"])

    def absorb(self, seen: Mapping[str, Any]) -> None:
        """Add what a worker process touched. Two processes that saw the same path in
        different states mean it changed during the run, so nothing is stored."""

        with self.lock:
            self.writes |= set(seen["writes"])
            self.incomplete += seen["incomplete"]
            for name in ("reads", "listings", "probes", "trees", "matches"):
                mine: dict[str, Any] = getattr(self, name)
                for path, state in seen[name].items():
                    if (
                        mine.setdefault(path, state) != state
                        and path not in self.writes
                    ):
                        self.incomplete.append(f"processes disagree on {path}")

    def on_probe(self, path: object) -> None:
        normalized = _norm(path)
        if normalized is None:
            if isinstance(path, int):
                self.flag("stat-by-descriptor")
            return
        with self.lock:
            if normalized not in self.probes:
                self.probes[normalized] = _probe(normalized)


_active: list[_Recorder] = []
_installed = False
_install_lock = threading.Lock()


_own_workers = threading.local()  # set only while ``submit_recorded`` starts a worker
_busy = (
    threading.local()
)  # the recorder's own scandir/readlink/stat are not the verifier's


def _silence_thread() -> None:
    _busy.on = True


def _hash_pool() -> ThreadPoolExecutor:
    """Threads that hash files for a receipt: what they open is not the verifier's."""

    return ThreadPoolExecutor(max_workers=8, initializer=_silence_thread)


@contextlib.contextmanager
def _bookkeeping() -> Iterator[None]:
    """The receipt module's own file work, invisible to every recording now open.

    Without it a check that reuses another check would record the inner receipt file as
    an input, and that file changes on its own."""

    before = getattr(_busy, "on", False)
    _busy.on = True
    try:
        yield
    finally:
        _busy.on = before


def _audit(event: str, args: tuple[object, ...]) -> None:
    if not _active or getattr(_busy, "on", False):
        return
    _busy.on = True
    try:
        for recorder in tuple(_active):
            recorder.on_event(event, args)
    finally:
        _busy.on = False


def _flag_all(reason: str) -> None:
    for recorder in tuple(_active):
        recorder.flag(reason)


def _dispatch_probe(path: object) -> None:
    if getattr(_busy, "on", False):
        return
    _busy.on = True
    try:
        for recorder in tuple(_active):
            recorder.on_probe(path)
    finally:
        _busy.on = False


def _install() -> None:
    """Permanently route stat/probe calls through the recorder dispatcher.

    Installed once and never removed, so overlapping or nested recordings cannot
    restore each other's functions; with no recording active each wrapper costs one
    empty-list check.
    """

    global _installed
    with _install_lock:
        if _installed:
            return
        sys.addaudithook(_audit)

        def wrap_stat(
            real: Callable[..., os.stat_result],
        ) -> Callable[..., os.stat_result]:
            def probing(
                path: object, *args: object, **kwargs: object
            ) -> os.stat_result:
                if _active:
                    if kwargs.get("dir_fd") is not None:
                        _flag_all("dir_fd")
                    _dispatch_probe(path)
                return real(path, *args, **kwargs)

            return probing

        def wrap_probe(real: Callable[..., bool]) -> Callable[..., bool]:
            def probing(path: object, *args: object, **kwargs: object) -> bool:
                if _active:
                    _dispatch_probe(path)
                return real(path, *args, **kwargs)

            return probing

        def wrap_open(real: Callable[..., int]) -> Callable[..., int]:
            def opening(path: object, *args: object, **kwargs: object) -> int:
                if _active and kwargs.get("dir_fd") is not None:
                    _flag_all("dir_fd")
                return real(path, *args, **kwargs)

            return opening

        wrapped: dict[object, object] = {
            _REAL_OPEN: wrap_open(_REAL_OPEN),
            _REAL_STAT: wrap_stat(_REAL_STAT),
            _REAL_LSTAT: wrap_stat(_REAL_LSTAT),
        }
        setattr(os, "open", wrapped[_REAL_OPEN])
        setattr(os, "stat", wrapped[_REAL_STAT])
        setattr(os, "lstat", wrapped[_REAL_LSTAT])
        # ``os.stat in os.supports_dir_fd`` style checks must keep answering as before.
        for capability in (
            os.supports_dir_fd,
            os.supports_fd,
            os.supports_follow_symlinks,
            os.supports_effective_ids,
        ):
            for real, replacement in wrapped.items():
                if real in capability:
                    capability.add(replacement)  # type: ignore[arg-type]
        for name, real_probe in _REAL_PATH_PROBES.items():
            setattr(os.path, name, wrap_probe(real_probe))
        _installed = True


@contextlib.contextmanager
def _record() -> Iterator[_Recorder]:
    _install()
    recorder = _Recorder()
    _active.append(recorder)
    try:
        yield recorder
    finally:
        _active.remove(recorder)


def _run_recorded(payload: bytes) -> tuple[Any, dict[str, Any]]:
    """In a worker: unpickle (which imports the step) and run it under a recorder."""

    with _record() as recorder:
        step, args, kwargs = pickle.loads(payload)  # noqa: S301 - made by our own parent
        value = step(*args, **kwargs)
    return value, {
        name: getattr(recorder, name)
        for name in (
            "reads",
            "writes",
            "listings",
            "probes",
            "incomplete",
            "trees",
            "matches",
        )
    }


def submit_recorded(
    pool: ProcessPoolExecutor, step: Callable[..., T], *args: Any, **kwargs: Any
) -> tuple[Future[Any], Callable[[], T]]:
    """Run ``step`` in ``pool`` so that a receipt of the caller still covers its reads.

    Returns the future and a function that waits for it, adds everything the worker
    touched to the recordings now open here, and returns the step's value. A step that
    cannot be pickled raises here, before the pool ever sees it."""

    payload = pickle.dumps((step, args, kwargs))
    _own_workers.starting = True
    try:
        future = pool.submit(_run_recorded, payload)
    finally:
        _own_workers.starting = False

    def finish() -> T:
        value, seen = future.result()
        for recorder in tuple(_active):
            recorder.absorb(seen)
        return cast(T, value)

    return future, finish


def _repo_head(repo_root: Path) -> str:
    """The checkout's HEAD commit (what the verifiers' own ``git rev-parse`` returns)."""

    try:
        done = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        return done.stdout.strip() if done.returncode == 0 else "no-git"
    except (OSError, subprocess.SubprocessError):
        return "no-git"


def tool_identity(repo_root: Path) -> str:
    """Digest of every repository ``.py`` under tools/, packages/ and acceptance/,
    ``uv.lock`` and the Python version. Recomputed per call: a source edit between
    two calls in one process changes the key."""

    rows: list[list[str]] = []
    for top in ("tools", "packages", "acceptance"):
        for path in sorted((repo_root / top).rglob("*.py")):
            if "__pycache__" in path.parts or ".venv" in path.parts:
                continue
            rows.append(
                [
                    path.relative_to(repo_root).as_posix(),
                    _file_digest(str(path)) or "unreadable",
                ]
            )
    rows.append(["uv.lock", _file_digest(str(repo_root / "uv.lock")) or "absent"])
    rows.append(["python", sys.version])
    return _sha(rows)


def _excluded(path: str, code_roots: tuple[str, ...], exclude: tuple[str, ...]) -> bool:
    """Compiled code and python sources under the identity roots (covered by the
    tool identity), the interpreter's own tree, and explicitly excluded roots.
    Windows device paths (pipes, NUL) are not files: a pipe's name is new every run."""

    if path.startswith("\\\\.\\") or path.endswith((".pyc", ".pyd", ".dll")):
        return True
    if any(path == root or path.startswith(root + os.sep) for root in exclude):
        return True
    return path.endswith(".py") and any(
        path.startswith(root + os.sep) for root in code_roots
    )


def _environment_digest() -> str:
    selected = {
        name: value
        for name, value in sorted(os.environ.items())
        if name.startswith("QE_")
        and name not in (stage_timing.TIMING_LOG_ENV, MODE_ENV)
    }
    selected.update({name: os.environ.get(name, "") for name in _ENV_NAMES})
    selected["cwd"] = os.getcwd()
    return _sha(selected)


_memory: dict[str, dict[str, object]] = {}
_memory_lock = threading.Lock()


def receipt_directory(state_root: Path) -> Path:
    """Beside the state root, not inside it: a node's declared create-only outputs may
    live under the state root, and a receipt written there before the node runs would
    look like output that predates its pipeline receipt."""

    return state_root.parent / f"{state_root.name}.{RECEIPT_DIRECTORY}"


def persistence_enabled() -> bool:
    """Cross-process reuse is opt-in (``persist`` or ``refresh``); the default keeps
    receipts in this process only (#883 1b). Plan/status never persist."""

    return PERSIST.get() and os.environ.get(MODE_ENV, "") in {"persist", "refresh"}


def _receipt_path(state_root: Path | None, name: str, key: str) -> Path | None:
    if state_root is None or not persistence_enabled():
        return None
    return receipt_directory(state_root) / f"{name}-{key[:32]}.json"


def _read_stored(
    state_root: Path | None, name: str, key: str
) -> dict[str, object] | None:
    path = _receipt_path(state_root, name, key)
    if path is not None and (path.is_symlink() or not path.is_file()):
        return None  # a deleted or replaced receipt file is not served from memory
    with _memory_lock:
        stored = _memory.get(key)
    if stored is not None:
        return stored
    if path is None:
        return None
    try:
        document = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict):
        return None
    body = document.get("body")
    if (
        document.get("schema_version") != RECEIPT_SCHEMA
        or not isinstance(body, dict)
        or document.get("receipt_sha256") != _sha(body)
        or body.get("key") != key
        or body.get("name") != name
    ):
        return None
    return document


def _covered(body: Mapping[str, Any]) -> dict[str, Any]:
    """What a receipt that just revalidated depends on, in the recorder's own terms."""

    reads: dict[str, tuple[int, int] | None] = {}
    for path in body["reads"]:
        info = _REAL_STAT(path)
        reads[path] = (info.st_size, info.st_mtime_ns)
    return {
        "reads": reads,
        "writes": list(body["writes"]),
        "listings": body["listings"],
        "probes": body["probes"],
        "trees": {path: _tree_fingerprint(path) for path in body.get("trees", {})},
        "matches": body["matches"],
        "incomplete": [],
    }


def _revalidate(body: Mapping[str, object]) -> str | None:
    """None if every recorded read, listing, probe and write still holds, else why."""

    reads = body["reads"]
    writes = body["writes"]
    listings = body["listings"]
    probes = body["probes"]
    assert (
        isinstance(reads, dict)
        and isinstance(writes, dict)
        and isinstance(listings, dict)
        and isinstance(probes, dict)
    )
    trees = body.get("trees", {})
    assert isinstance(trees, dict)
    matches = body["matches"]
    assert isinstance(matches, dict)
    for question, answer in matches.items():
        if _child_matches(question) != answer:
            return f"answer differs: {question}"
    for path, expected_tree in trees.items():
        if _tree_digest(path) != expected_tree:
            return f"tree differs: {path}"
    paths = sorted({*reads, *writes})
    with _hash_pool() as pool:
        digests = dict(zip(paths, pool.map(_file_digest, paths), strict=True))
    for path, expected in {**writes, **reads}.items():
        if digests[path] != expected:
            return f"file differs: {path}"
    for path, listing in listings.items():
        if _listing_digest(path) != listing:
            return f"listing differs: {path}"
    for path, expected_probe in probes.items():
        if _probe(path) != expected_probe:
            return f"probe differs: {path}"
    return None


def _build_body(
    name: str,
    key: str,
    recorder: _Recorder,
    result_json: str,
    code_roots: tuple[str, ...],
    exclude: tuple[str, ...],
) -> tuple[dict[str, object] | None, str]:
    """The receipt body, or (None, reason) when the recording cannot be trusted."""

    if recorder.incomplete:
        return None, "incomplete read-set: " + ",".join(
            sorted(set(recorder.incomplete))
        )
    keep = [p for p in sorted(recorder.reads) if not _excluded(p, code_roots, exclude)]
    wrote = [
        p for p in sorted(recorder.writes) if not _excluded(p, code_roots, exclude)
    ]
    with _hash_pool() as pool:
        digests = dict(zip(keep, pool.map(_file_digest, keep), strict=True))
        written = dict(zip(wrote, pool.map(_file_digest, wrote), strict=True))
    reads: dict[str, str] = {}
    for path in keep:
        if os.path.isdir(path):
            continue
        before, digest = recorder.reads[path], digests[path]
        if digest is None:
            if before is None:
                continue  # never existed; the probe recorded at open time covers it
            return None, f"input vanished during verification: {path}"
        if before is None:
            return None, f"input appeared during verification: {path}"
        info = _REAL_STAT(path)
        if (info.st_size, info.st_mtime_ns) != before:
            return None, f"input changed during verification: {path}"
        reads[path] = digest
    for path, observed in recorder.listings.items():
        if (
            not _excluded(path, code_roots, exclude)
            and _listing_digest(path) != observed
        ):
            return None, f"directory changed during verification: {path}"
    for question, answer in recorder.matches.items():
        if _child_matches(question) != answer:
            return None, f"answer changed during verification: {question}"
    trees: dict[str, str] = {}
    for path, fingerprint in recorder.trees.items():
        digest_now = _tree_digest(path)
        if digest_now is None or _tree_fingerprint(path) != fingerprint:
            return None, f"tree changed during verification: {path}"
        trees[path] = digest_now
    probes: dict[str, list[object]] = {}
    created = tuple(
        root + os.sep for root in (*recorder.writes, *exclude) if root
    )  # directories the verifier itself brought into being (mkdir of its own output)
    for path, observed_probe in recorder.probes.items():
        if _excluded(path, code_roots, exclude) or path in recorder.writes:
            continue
        if any(prefix.startswith(path + os.sep) for prefix in created):
            continue  # an ancestor of its own output: the written file's digest covers it
        if _probe(path) != observed_probe:
            return None, f"probed path changed during verification: {path}"
        probes[path] = observed_probe
    listings = {
        path: observed
        for path, observed in sorted(recorder.listings.items())
        if observed is not None and not _excluded(path, code_roots, exclude)
    }
    return (
        {
            "name": name,
            "key": key,
            "reads": reads,
            "trees": trees,
            "matches": dict(sorted(recorder.matches.items())),
            "listings": listings,
            "probes": {p: probes[p] for p in sorted(probes)},
            "writes": {p: d for p, d in written.items() if d is not None},
            "result": result_json,
        },
        "",
    )


def _roundtrip_json(value: object) -> str | None:
    """Canonical JSON of ``value`` if it survives a JSON round trip unchanged."""

    try:
        text = _canonical(value).decode("ascii")
        return text if json.loads(text) == value else None
    except (TypeError, ValueError):
        return None


def _store(
    state_root: Path | None, name: str, key: str, body: dict[str, object]
) -> None:
    document = {
        "schema_version": RECEIPT_SCHEMA,
        "body": body,
        "receipt_sha256": _sha(body),
    }
    path = _receipt_path(state_root, name, key)
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.is_symlink():
                return
            temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            temporary.write_bytes(_canonical(document))
            os.replace(temporary, path)
        except OSError:
            return
    with _memory_lock:
        _memory[key] = document


def _blob_path(state_root: Path | None, name: str, key: str) -> Path | None:
    path = _receipt_path(state_root, name, key)
    return None if path is None else path.with_suffix(".blob")


def _write_blob(state_root: Path | None, name: str, key: str, data: bytes) -> bool:
    path = _blob_path(state_root, name, key)
    if path is None:
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            return False
        temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        temporary.write_bytes(data)
        os.replace(temporary, path)
        return True
    except OSError:
        return False


def _read_blob(
    state_root: Path | None, name: str, key: str, result_json: str
) -> bytes | None:
    """The sidecar bytes iff their sha256 equals the digest the receipt recorded."""

    path = _blob_path(state_root, name, key)
    if path is None or path.is_symlink() or not path.is_file():
        return None
    try:
        data = path.read_bytes()
        recorded = json.loads(result_json)["blob_sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return data if hashlib.sha256(data).hexdigest() == recorded else None


def clear_memory_receipts() -> None:
    with _memory_lock:
        _memory.clear()


def run_with_receipt(
    name: str,
    identity: Mapping[str, object],
    *,
    repo_root: Path,
    state_root: Path | None,
    compute: Callable[[], T],
    on_reuse: Callable[[str], None] | None = None,
    exclude_roots: tuple[Path, ...] = (),
    blob_codec: tuple[Callable[[T], bytes], Callable[[bytes], T]] | None = None,
) -> T:
    """Run ``compute`` once per key; later calls re-hash the read-set and reuse it.

    ``blob_codec`` (dumps, loads) is for results that are not JSON-native (large byte
    payloads): the result is stored in a sidecar file whose sha256 is the receipt's
    result, so it is loaded only after that digest matches. Blob results are stored
    only when persistence is on (a sidecar needs a directory).

    ``compute`` must return JSON-native data (checked: anything that does not
    round-trip unchanged is returned but never stored). ``identity`` is the
    caller's own binding (spec hash, state root, ...); the tool identity, working
    directory and selected environment are added here. ``exclude_roots`` are
    directories the verifier only writes bookkeeping into.
    """

    mode = os.environ.get(MODE_ENV, "")
    if mode == "off" or sys.version_info[:2] != SUPPORTED_PYTHON:
        return compute()
    with _bookkeeping():  # it asks git for the revision; an outer check binds it itself
        key = _sha(
            {
                "name": name,
                "identity": dict(identity),
                "tool": tool_identity(repo_root),
                "head": _repo_head(repo_root),
                "os": platform.platform(),
                "environment": _environment_digest(),
            }
        )
    code_roots = tuple(
        os.path.abspath(root)
        for root in (
            repo_root / "tools",
            repo_root / "packages",
            repo_root / "acceptance",
        )
    )
    # the timing log grows during every check, and no check reads it
    timing_logs = [Path(log)] if (log := os.environ.get(TIMING_LOG_ENV)) else []
    exclude = tuple(
        os.path.abspath(root)
        for root in (
            Path(sys.prefix),
            Path(sys.base_prefix),
            *exclude_roots,
            *timing_logs,
        )
    )
    with _bookkeeping():
        stored = _read_stored(state_root, name, key)
    still_valid = False
    if stored is not None:
        body = stored["body"]
        assert isinstance(body, dict)
        with stage_timing.stage("verification_receipt", verifier=name) as extra:
            with _bookkeeping():
                reason = _revalidate(body)
            extra["outcome"] = "hit" if reason is None else "stale"
            if reason is not None:
                extra["reason"] = reason[:200]
        still_valid = reason is None
        if still_valid and mode != "refresh":
            with _bookkeeping():
                blob = (
                    None
                    if blob_codec is None
                    else _read_blob(state_root, name, key, str(body["result"]))
                )
            if blob_codec is None or blob is not None:
                decoded: Any = None
                if blob_codec is None or blob is None:
                    decoded = json.loads(str(body["result"]))
                    usable = True
                else:
                    try:
                        decoded, usable = blob_codec[1](blob), True
                    except Exception:  # noqa: BLE001 - an undecodable blob is a miss
                        usable = False
                if usable:
                    outer = tuple(_active)
                    if (
                        outer
                    ):  # this check runs inside another one that is being recorded
                        with _bookkeeping():
                            seen = _covered(body)
                        for recorder in outer:
                            recorder.absorb(seen)
                    if on_reuse is not None:
                        on_reuse(str(stored["receipt_sha256"]))
                    return decoded  # type: ignore[no-any-return]
            still_valid = False  # blob missing or altered: recompute and replace it
    with _record() as recorder:
        result = compute()
    blob_bytes: bytes | None = None
    if blob_codec is not None:
        if _receipt_path(state_root, name, key) is None:
            return result  # no sidecar directory without persistence
        try:
            blob_bytes = blob_codec[0](result)
        except Exception:  # noqa: BLE001 - unpicklable result: serve it live, store nothing
            return result
        result_json = _roundtrip_json(
            {"blob_sha256": hashlib.sha256(blob_bytes).hexdigest()}
        )
    else:
        result_json = _roundtrip_json(result)
    with stage_timing.stage("verification_receipt_store", verifier=name) as extra:
        if result_json is None:
            body_new, why = None, "result is not JSON-native"
        else:
            with _bookkeeping():
                body_new, why = _build_body(
                    name, key, recorder, result_json, code_roots, exclude
                )
        extra["outcome"] = "stored" if body_new is not None else "skipped"
        if body_new is None:
            extra["reason"] = why[:300]
    if body_new is not None:
        if stored is not None and still_valid and mode == "refresh":
            old_body = stored["body"]
            assert isinstance(old_body, dict)
            if any(
                old_body[field] != body_new[field]
                for field in (
                    "result",
                    "reads",
                    "trees",
                    "matches",
                    "listings",
                    "probes",
                )
            ):
                raise VerificationReceiptMismatch(
                    f"live re-run of {name} disagrees with its stored receipt"
                )
        with _bookkeeping():
            if blob_bytes is not None and not _write_blob(
                state_root, name, key, blob_bytes
            ):
                return result
            _store(state_root, name, key, body_new)
    return result


_SAFE_CLASSES = {
    # Containers and numbers are pickle opcodes and never reach find_class; a builtin
    # callable (bytes, range, ...) would let a forged REDUCE allocate unbounded memory.
    ("collections", "OrderedDict"),
    ("decimal", "Decimal"),
    ("datetime", "date"),
    ("datetime", "datetime"),
    ("datetime", "time"),
    ("datetime", "timedelta"),
    ("pathlib", "PurePosixPath"),
    ("pathlib", "PureWindowsPath"),
    ("pathlib", "WindowsPath"),
    ("pathlib", "PosixPath"),
}


class _RestrictedUnpickler(pickle.Unpickler):
    """Plain data only: a forged sidecar cannot name a callable to run on load."""

    def find_class(self, module: str, name: str) -> object:
        if (module, name) not in _SAFE_CLASSES:
            raise pickle.UnpicklingError(
                f"class not allowed in a receipt blob: {module}.{name}"
            )
        return super().find_class(module, name)


def _restricted_loads(data: bytes) -> Any:
    return _RestrictedUnpickler(io.BytesIO(data)).load()


RENDER_REUSE_ENV = "QE_RENDER_REUSE"
RENDER_STATE_ENV = "QE_RENDER_STATE_ROOT"


RENDER_TOKEN_ENV = "QE_RENDER_RUN_TOKEN"
PROVISIONAL_MARKER = "PROVISIONAL.json"
PROVISIONAL_SCHEMA = "qe-provisional-refresh/1"
RESOLVED_CYCLE = "resolved-cycle.json"
RENDER_CACHE_DIR = "render-cache"


def provisional_token(cycle: Path) -> str | None:
    """sha256 of the cycle's PROVISIONAL.json, or None unless it stamps a provisional tier."""

    path = cycle / PROVISIONAL_MARKER
    try:
        raw = path.read_bytes()
        stamp = json.loads(raw)
    except (OSError, ValueError):
        return None
    if (
        not isinstance(stamp, dict)
        or stamp.get("tier") != "PROVISIONAL"
        or stamp.get("not_a_release") is not True
        or stamp.get("schema_version") != PROVISIONAL_SCHEMA
    ):
        return None
    try:
        resolved = json.loads((cycle / RESOLVED_CYCLE).read_bytes())
    except (OSError, ValueError):
        return None
    manifest_sha = stamp.get("cycle_manifest_sha256")
    if (
        not isinstance(resolved, dict)
        or not isinstance(manifest_sha, str)
        or not manifest_sha
        or resolved.get("cycle_manifest_sha256") != manifest_sha
    ):
        return None  # the stamp is for another cycle's manifest
    return hashlib.sha256(raw).hexdigest()


def stage_render_env(env: dict[str, str], cycle: Path) -> None:
    """Driver-owned: every stage child starts without render reuse; only a cycle stamped
    PROVISIONAL gets it, bound to that stamp by a token. A release cycle has no path in."""

    for key in (RENDER_REUSE_ENV, RENDER_STATE_ENV, RENDER_TOKEN_ENV):
        env.pop(key, None)
    stamp_sha = provisional_token(cycle)
    if stamp_sha is None:
        return
    cache = cycle / RENDER_CACHE_DIR
    cache.mkdir(parents=True, exist_ok=True)
    env[RENDER_REUSE_ENV] = "provisional"
    env[RENDER_STATE_ENV] = str(cache)
    env[RENDER_TOKEN_ENV] = stamp_sha


def render_reuse_authorized(env: Mapping[str, str] | None = None) -> bool:
    """True when reuse is unset, or set with the token of the provisional cycle that owns
    the cache directory. A release builder calls this and refuses on False."""

    env = os.environ if env is None else env
    if not env.get(RENDER_REUSE_ENV):
        return True
    state = env.get(RENDER_STATE_ENV)
    supplied = env.get(RENDER_TOKEN_ENV)
    if not state or not supplied:
        return False
    actual = provisional_token(Path(state).parent)
    return actual is not None and hmac.compare_digest(actual, supplied)


def render_reuse_covers(
    output_root: Path, env: Mapping[str, str] | None = None
) -> bool:
    """True when ``output_root`` lies inside the provisional cycle that owns the cache."""

    env = os.environ if env is None else env
    state = env.get(RENDER_STATE_ENV)
    if not state:
        return False
    try:
        Path(output_root).resolve().relative_to(Path(state).parent.resolve())
    except ValueError:
        return False
    return True


def render_reuse_enabled() -> bool:
    """Only the refresh driver sets this, and only for a PROVISIONAL run (#885 1d); a
    process that merely inherited the two variables, without the stamp-bound token, renders live."""

    return (
        os.environ.get(RENDER_REUSE_ENV) == "provisional"
        and bool(os.environ.get(RENDER_STATE_ENV))
        and render_reuse_authorized()
    )


def _argument_identity(value: object) -> object:
    if isinstance(value, (bytes, bytearray)):
        return {"bytes_sha256": hashlib.sha256(bytes(value)).hexdigest()}
    if isinstance(value, os.PathLike):
        return {"path": os.fspath(value)}
    if isinstance(value, Mapping):
        return {
            str(k): _argument_identity(v) for k, v in sorted(value.items(), key=str)
        }
    if isinstance(value, (list, tuple)):
        return [_argument_identity(v) for v in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return {"repr": repr(value)}  # unknown type: still part of the key, never dropped


def reuse_render(
    name: str,
    args: Sequence[object],
    kwargs: Mapping[str, object],
    *,
    repo_root: Path,
    compute: Callable[[], Any],
) -> Any:
    """``compute`` (a deterministic render of files it reads) once per input state.

    Release runs never set ``QE_RENDER_REUSE``: they call ``compute`` directly. A hit
    returns the pickled result of the earlier render only after the receipt's
    read-set is re-hashed unchanged and the sidecar digest matches.
    """

    if not render_reuse_enabled() or os.environ.get(MODE_ENV) == "off":
        return compute()
    return _stored_render(
        name,
        args,
        kwargs,
        repo_root=repo_root,
        state_root=Path(os.environ[RENDER_STATE_ENV]),
        compute=compute,
    )


CHECK_RECEIPT_ENV = "QE_CHECK_RECEIPT_ROOT"


def reuse_verified_render(
    name: str,
    args: Sequence[object],
    kwargs: Mapping[str, object],
    *,
    repo_root: Path,
    compute: Callable[[], Any],
) -> Any:
    """The render a *check* compares a candidate with, made in full once per input state.

    For checks only: a build never calls this, neither to read nor to store, so the first
    check still renders everything itself and compares two independent renders. The release
    driver names the directory; without it, or when receipts are ``off`` or ``refresh``,
    every check renders live."""

    root = os.environ.get(CHECK_RECEIPT_ENV)
    if not root or os.environ.get(MODE_ENV) in {"off", "refresh"}:
        return compute()
    return _stored_render(
        name,
        args,
        kwargs,
        repo_root=repo_root,
        state_root=Path(root),
        compute=compute,
    )


def reuse_check(
    name: str,
    args: Sequence[object],
    kwargs: Mapping[str, object],
    *,
    repo_root: Path,
    compute: Callable[[], T],
) -> T:
    """A check that returns plain JSON data, run in full once per release cycle and input state.

    Active only where the release driver names the directory (``QE_CHECK_RECEIPT_ROOT``);
    everywhere else, and when receipts are ``off``, the check simply runs. ``refresh`` runs it
    live and fails if it disagrees with the stored pass. A failure is never stored."""

    root = os.environ.get(CHECK_RECEIPT_ENV)
    if not root:
        return compute()
    return run_with_receipt(
        name,
        {
            "args": _argument_identity(list(args)),
            "kwargs": _argument_identity(dict(kwargs)),
        },
        repo_root=repo_root,
        state_root=Path(root),
        compute=compute,
    )


def _stored_render(
    name: str,
    args: Sequence[object],
    kwargs: Mapping[str, object],
    *,
    repo_root: Path,
    state_root: Path,
    compute: Callable[[], Any],
) -> Any:
    identity = {
        "args": _argument_identity(list(args)),
        "kwargs": _argument_identity(dict(kwargs)),
    }
    restore = PERSIST.set(True)
    previous = os.environ.get(MODE_ENV)
    os.environ[MODE_ENV] = "persist"
    try:
        return run_with_receipt(
            name,
            identity,
            repo_root=repo_root,
            state_root=state_root,
            compute=compute,
            blob_codec=(lambda v: pickle.dumps(v, protocol=4), _restricted_loads),
        )
    finally:
        PERSIST.reset(restore)
        if previous is None:
            os.environ.pop(MODE_ENV, None)
        else:
            os.environ[MODE_ENV] = previous
