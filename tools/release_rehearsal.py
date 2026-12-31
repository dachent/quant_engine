"""Rehearsal mode: a proof run writes only under its own folder.

A run or cycle config that names ``rehearsal_root`` gets two things.  The release roots are a
copy of the live ones under ``<rehearsal_root>/mirror`` (:func:`seed_mirror`), so the dry run has
a predecessor to build against.  And a write guard refuses, in this process and in every Python
child, to open for writing, create, move, link or delete anything outside ``rehearsal_root``.

The guard is a ``sys.addaudithook``: it sees Python writes only.  Native writers (pyarrow, git,
Node) are not seen, which is why the release roots are also redirected.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import json
import os
from pathlib import Path
import sys
from typing import Any

ENV = "QE_WRITE_ONLY_UNDER"
GUARD_DIR = Path(__file__).resolve().parent / "rehearsal_guard"
# stages that publish, record or archive a release have nothing to do in a rehearsal
REFUSED_STAGES = frozenset(
    {"commit", "post-commit-verify", "archive", "release-record", "pack-evidence"}
)
# run config keys whose value a stage writes into
WRITE_KEYS = (
    "cycle",
    "run",
    "calendar_attempt_run",
    "workspace_root",
    "build_portfolio_root",
    "portfolio_root",
    "coordination_root",
    "replica_workspace",
    "evidence_dest",
    "qa",
    "retained_cache_base",
    "retained_cache_store",
)
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_EVENTS = {  # event: how many leading arguments are paths it changes
    "os.mkdir": 1,
    "os.remove": 1,
    "os.rmdir": 1,
    "os.rename": 2,
    "os.link": 2,
    "os.symlink": 2,
    "os.truncate": 1,
    "os.utime": 1,
    "shutil.rmtree": 1,
}
_installed: list[str] = []


class RehearsalError(ValueError):
    pass


def _real(path: str) -> str:
    """The path with junctions resolved, comparable across spellings."""

    text = os.path.abspath(path)
    if text.startswith("\\\\?\\"):
        text = text[4:]
    return os.path.normcase(os.path.realpath(text))


def inside(path: str, root: str) -> bool:
    target, base = _real(path), _real(root).rstrip("\\/")
    return target == base or target.startswith(base + os.sep)


def _check(path: Any, event: str) -> None:
    if not isinstance(path, (str, bytes, os.PathLike)):
        return  # a file descriptor: its open was already checked
    text = os.fsdecode(path)
    if text.lower() in ("nul", os.devnull) or text.startswith("\\\\.\\"):
        return
    if event == "os.mkdir" and os.path.isdir(text):
        return  # mkdir(exist_ok=True) of an existing folder changes nothing
    if not any(inside(text, root) for root in _installed):
        raise PermissionError(
            f"rehearsal: {event} {text} is outside {os.pathsep.join(_installed)}"
        )


def _hook(event: str, args: tuple[Any, ...]) -> None:
    if event == "open":
        path, mode, flags = args
        writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            isinstance(flags, int) and flags & _WRITE_FLAGS
        )
        if writes:
            _check(path, event)
    elif event in _PATH_EVENTS:
        for path in args[: _PATH_EVENTS[event]]:
            _check(path, event)


def guard_from_env() -> None:
    """Install the guard when the environment names the writable roots."""

    roots = [r for r in os.environ.get(ENV, "").split(os.pathsep) if r]
    if roots and not _installed:
        _installed.extend(roots)
        sys.addaudithook(_hook)


def enforce(root: str | Path, environ: MutableMapping[str, str] | None = None) -> None:
    """Guard this process and every Python child it starts."""

    env = os.environ if environ is None else environ
    base = Path(root).resolve()
    temp = base / "tmp"
    temp.mkdir(parents=True, exist_ok=True)
    env[ENV] = os.pathsep.join(str(path) for path in writable(base))
    env["TMP"] = env["TEMP"] = env["TMPDIR"] = str(temp)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    paths = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    if str(GUARD_DIR) not in paths:  # the guard, and tools/ for its import
        env["PYTHONPATH"] = os.pathsep.join(
            [str(GUARD_DIR), *paths, str(GUARD_DIR.parent)]
        )
    if environ is None:
        sys.dont_write_bytecode = True
        import tempfile

        tempfile.tempdir = str(temp)
        guard_from_env()


def writable(base: Path) -> list[Path]:
    """The run folder and, for a scratch run, the cache store its sibling runs share (not live data)."""

    shared = [base.parent / "cache-store"] if (base / ".run.json").is_file() else []
    return [base, *shared]


def check_config(config: Mapping[str, Any]) -> None:
    """Every place a stage writes is inside the rehearsal root."""

    root = str(config["rehearsal_root"])
    for key in WRITE_KEYS:
        value = config.get(key)
        if value and not inside(str(value), root):
            raise RehearsalError(
                f"rehearsal: config {key}={value} is outside rehearsal_root {root}"
            )


def mirror_root(root: str | Path) -> Path:
    return Path(root) / "mirror"


def seed_mirror(data_root: Path, root: Path) -> Path:
    """Copy the live release roots, read-only, to ``<root>/mirror/dataPortfolio``."""

    from portfolio_pipeline_materialize import PRODUCTION_ROOTS, PROVIDER_ROOTS
    from quant_engine.core import REPLICA_MARKER_NAME, read_release
    from release_replica import copy_replica

    mirror = mirror_root(root)
    if (mirror / REPLICA_MARKER_NAME).is_file():
        return mirror / "dataPortfolio"
    portfolio = data_root / "dataPortfolio"
    coordination = portfolio / "releases-refresh-2026"
    roots = {key: portfolio / rel for key, rel in PRODUCTION_ROOTS.items()}
    roots.update({key: data_root / name for key, name in PROVIDER_ROOTS.items()})
    pointer = coordination / "CURRENT_RELEASE.json"
    release_id = json.loads(pointer.read_bytes())["release_id"]
    manifest, _ = read_release(coordination, release_id)
    spec = root / "mirror-source-spec.json"
    spec.write_text(
        json.dumps(
            {
                "coordination_root": str(coordination),
                "roots": {k: str(v) for k, v in roots.items()},
                "companions": [
                    {"root_id": c.root_id, "relative_path": c.relative_path}
                    for c in manifest.companions
                ],
            },
            default=str,
        ),
        encoding="utf-8",
    )
    copy_replica(spec, data_root, mirror)
    return mirror / "dataPortfolio"
