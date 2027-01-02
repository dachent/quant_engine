"""The release driver's cache setup and disk rules. Nobody unpacks a cache by hand.

* The newest archive's saved calculations are unpacked once into a store outside the cycles
  (``retained_cache_store``, keyed by the archive manifest's sha256) and hard-linked into each
  cycle's ``retained_cache_base``.
* A new cycle drops the cache and run directory of an earlier, uncommitted cycle of the same
  cutoff.  Only a cycle that wrote ``cycle-owned-outputs.json`` is ever touched.
* A run refuses to start below ``free_space_floor_gb`` and warns above ``scratch_budget_gb``.
* Other finished and superseded runs are removed too (``release_sweep``).
* Caches never go into a scratch run marked evidence or keep: those are never swept.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import time
from typing import Any

from quant_engine.core import CacheBaseError

import release_archive
import release_cache_base
import release_sweep

OWNED = "cycle-owned-outputs.json"
BUDGET_GB = 40
GIB = 1024**3


class CacheSetupError(ValueError):
    """The run must not start."""


def _is_link(path: Path) -> bool:
    info = os.lstat(path)
    reparse = getattr(info, "st_file_attributes", 0) & 0x400  # a Windows junction
    return stat.S_ISLNK(info.st_mode) or bool(reparse)


def _absolute(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def _refuse_kept(path: Path) -> None:
    for parent in (path, *path.parents):
        marker = parent / ".run.json"
        if not marker.is_file():
            continue
        try:
            run = json.loads(marker.read_text(encoding="utf-8-sig"))
        except ValueError as exc:
            raise CacheSetupError(
                f"scratch run marker is unreadable: {marker}"
            ) from exc
        if run.get("keep") or run.get("class") == "evidence":
            raise CacheSetupError(
                f"{path} lies in the scratch run {parent} (class {run.get('class')}, "
                "kept): a cache there is never swept. Put the cycle and the cache store "
                "in an experiment run (New-ScratchRun.ps1 -Class experiment)"
            )


def archive_root(values: Mapping[str, str]) -> Path | None:
    workspace = values.get("source_workspace")
    return Path(workspace) / "evidence" / "release-archives" if workspace else None


def seedable(values: Mapping[str, str]) -> bool:
    """An archive with saved calculations exists, so an absent cache base is not a cold run."""

    root = archive_root(values)
    if root is None or not (root / release_archive.LATEST).is_file():
        return False
    try:
        return any(release_archive.latest(root).glob("cache-*.zip"))
    except release_archive.ArchiveError:
        return False


def default_store(cycle: Path) -> Path:
    """Beside the scratch runs, so every run links one unpacked copy (11 GB each otherwise)."""

    for parent in cycle.parents:
        if (parent / ".run.json").is_file():
            return parent.parent / "cache-store"
    return cycle.parent / "cache-store"


def seed_from_store(values: Mapping[str, str], cycle: Path) -> Path | None:
    """Give the cycle its cache base, unpacking the newest archive only if the store lacks it."""

    if "retained_cache_base" not in values:
        return None
    base = Path(values["retained_cache_base"])
    if (base.exists() and any(base.iterdir())) or not seedable(values):
        return None
    if base.exists():
        base.rmdir()
    root = archive_root(values)
    assert root is not None  # seedable
    store = Path(values.get("retained_cache_store") or default_store(cycle))
    _refuse_kept(store)
    try:
        archive = release_archive.latest(root)
        manifest = (archive / release_archive.MANIFEST).read_bytes()
        key = hashlib.sha256(manifest).hexdigest()[:16]
        stored = store / key / "cachebase"
        if not stored.exists():
            # unpacked beside its final name, so a killed restore is never used
            partial = store / f"{key}.partial-{os.getpid()}" / "cachebase"
            release_archive.restore(archive, cache_base=partial)
            os.rename(partial.parent, store / key)
        marker = store / key / release_sweep.MARKER
        if not marker.is_file():  # so a sweep can remove it once a newer archive exists
            marker.write_text(
                json.dumps({"class": "tmp", "keep": False, "purpose": "cache store"}),
                encoding="utf-8",
            )
        release_cache_base.seed(stored, base)
    except (release_archive.ArchiveError, CacheBaseError) as exc:
        raise CacheSetupError(f"cache seed failed: {exc}") from exc
    return base


def _created(cycle: Path) -> int:
    """When the driver first set this cycle up; now for one it has not."""

    marker = cycle / OWNED
    if marker.is_file():
        return int(json.loads(marker.read_bytes())["created"])
    return time.time_ns()


def _remove_tree(path: Path) -> None:
    """rmtree that also removes a cache's sealed (read-only) files; links inside go, their targets stay."""

    def unseal(function: Callable[..., Any], name: str, _error: object) -> None:
        os.chmod(name, stat.S_IWRITE | stat.S_IREAD)
        function(name)

    shutil.rmtree(path, onerror=unseal)


def drop_superseded(
    config: Mapping[str, Any], values: Mapping[str, str], cycle: Path
) -> list[Path]:
    """Remove what earlier, uncommitted cycles of this cutoff wrote for themselves."""

    cutoff = values.get("requested_as_of")
    if not cutoff or not cycle.parent.is_dir():
        return []
    # a path the current config still names (an earlier attempt's run) is in use
    named = [
        _absolute(Path(v)) for v in _strings(config) if "/" in v.replace("\\", "/")
    ]
    removed: list[Path] = []
    mine = _created(cycle)
    for other in sorted(cycle.parent.iterdir()):
        marker = other / OWNED
        if _absolute(other) == _absolute(cycle) or not marker.is_file():
            continue
        if _is_link(other) or (other / "production" / "execute-commit.json").exists():
            continue
        owned = json.loads(marker.read_bytes())
        # running an older cycle again never takes a newer one's work
        newer = int(owned["created"]) > mine
        if owned.get("cutoff") != cutoff or newer or _running(other):
            continue
        for text in owned.get("outputs", []):
            path = Path(text)
            here = _absolute(path)
            if not here.startswith(_absolute(other) + os.sep):
                continue
            if not os.path.lexists(path) or _is_link(path):
                continue
            if any(n == here or n.startswith(here + os.sep) for n in named):
                continue
            _remove_tree(path)
            path.with_name(path.name + ".provenance.json").unlink(missing_ok=True)
            removed.append(path)
    return removed


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        value = list(value.values())
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _running(cycle: Path) -> bool:
    state = cycle / "release-driver-state.json"
    if not state.is_file():
        return False
    stages = json.loads(state.read_bytes()).get("stages", {})
    return any(record.get("status") == "running" for record in stages.values())


def prepare(
    config: Mapping[str, Any],
    values: Mapping[str, str],
    cycle: Path,
    *,
    free_bytes: Callable[[Path], int] = lambda p: shutil.disk_usage(p).free,
) -> None:
    """Before the first stage of ``release_driver.py run``."""

    keys = ("retained_cache_base", "retained_cache_root")
    caches = [Path(values[k]) for k in keys if k in values]
    for path in caches:
        _refuse_kept(path)
    for path in drop_superseded(config, values, cycle):
        print(f"cache: removed superseded {path}", flush=True)
    named = [v for v in _strings(config) if "/" in v.replace("\\", "/")]
    release_sweep.sweep_others(values, cycle, named)
    if "free_space_floor_gb" in values:
        probe = cycle
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        if free_bytes(probe) < float(values["free_space_floor_gb"]) * GIB:
            raise CacheSetupError(
                f"free space under {probe} is below the {values['free_space_floor_gb']} GB floor"
            )
    if config.get("cold_run") is not True:
        seeded = seed_from_store(values, cycle)
        if seeded:
            print(f"cache: seeded {seeded} from the store", flush=True)
    if caches:
        cycle.mkdir(parents=True, exist_ok=True)
        outputs = [str(p) for p in caches]
        outputs += [values["run"]] if "run" in values else []
        marker = {
            "created": _created(cycle),
            "cutoff": values.get("requested_as_of"),
            "outputs": outputs,
        }
        (cycle / OWNED).write_text(json.dumps(marker, indent=1), encoding="utf-8")


def over_budget(values: Mapping[str, str], cycle: Path) -> str | None:
    """A warning when the cycle holds more than its budget; hard-linked files count once."""

    budget = float(values.get("scratch_budget_gb", BUDGET_GB))
    seen: set[tuple[int, int]] = set()
    total = 0
    for folder, dirs, files in os.walk(cycle):
        dirs[:] = [d for d in dirs if not _is_link(Path(folder) / d)]
        for name in files:
            try:
                info = os.stat(os.path.join(folder, name), follow_symlinks=False)
            except OSError as exc:
                print(f"cache: not measured: {exc}", file=sys.stderr)
                continue
            if (info.st_dev, info.st_ino) not in seen:
                seen.add((info.st_dev, info.st_ino))
                total += info.st_size
    if total <= budget * GIB:
        return None
    return f"WARNING {cycle} holds {total / GIB:.1f} GB, over the {budget:g} GB scratch budget"
