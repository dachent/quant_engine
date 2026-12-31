"""Archive what a committed release was built from, and name the newest archive.

The scratch folder of a release is deleted after it. Without an archive the next refresh solves
every fit again and nobody can rebuild the release. ``create`` runs as the ``archive`` stage of the
release graph (``pack-evidence`` requires it), so a release cannot finish without one.

``create``   copies the run's inputs, provider downloads and saved calculations into
             ``<archive root>/<cutoff>-<release id>/``, reads every stored byte back, writes the
             manifest last and only then moves ``LATEST.json``. After that, and only then, the
             saved calculations of older archives are removed; their inputs and downloads stay.
``verify``   re-reads an archive and proves every file is what the manifest says.
``restore``  writes the files back and checks each one. ``--cache-base`` restores only the saved
             calculations, as the sealed base the next run's ``retained_cache_base`` names.

What goes in: every file under the run config's ``scratch_roots``, ``capture_evidence_root`` and
optional ``archive_sources``, plus any file or folder that the config, cycle manifest, roots file or
capture pins name outside them, plus any file outside them that an archived JSON file names. Left out: what a run writes (a cycle folder keeps only its own
top-level JSON files and ``in/``), sealed cache bases, environments and Git data. Equal files are
stored once, under their sha256.

A file that holds website login data is never copied. It is listed as ``withheld``, with the
governed copy of the same bytes when a provider root holds one; ``restore`` reads that copy.

Exit 0 on success, 1 on a refusal (named on stderr), 2 on usage errors.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import datetime, timezone
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import threading
from typing import Any
import zipfile
import zlib

from quant_engine.core import (
    COLD_CACHE_KINDS,
    CacheBaseError,
    promote_cache_base,
    verify_cache_base,
)

import release_cache_base

SCHEMA = "qe-release-archive/1"
LATEST_SCHEMA = "qe-release-archive-latest/1"
MANIFEST = "manifest.json"
LATEST = "LATEST.json"
CACHE_REMOVED = "CACHE-REMOVED.json"
DRIVER_STATE = "release-driver-state.json"
CACHE_LABEL = "cachebase"
PROVENANCE = CACHE_LABEL + ".provenance.json"
SHARDS = 8
SKIPPED_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules"})
# config keys whose paths are programs or places the run writes to, not inputs
NOT_INPUTS = frozenset(
    {
        "python",
        "playwright_executable",
        "playwright_module",
        "repo_root",
        "replica_workspace",
        "evidence_dest",
        "cycle",
        "run",
        "qa",
        "retained_cache_root",
        "retained_cache_base",
    }
)
REFERENCE_FILES = ("cycle_manifest", "cycle_roots_file", "capture_pins")
_Q = rb'\\?"'
_VALUE = rb"(?!\[?redacted|<|\*)[^\"\\]{8,}"
LOGIN = re.compile(
    rb"(?i)"
    + (_Q + rb"name" + _Q + rb"\s*:\s*" + _Q)
    + rb"(?:set-cookie|cookie|authorization|x-[a-z-]{0,40}token)"
    + (_Q + rb"\s*,\s*" + _Q + rb"value" + _Q + rb"\s*:\s*" + _Q + _VALUE)
    + rb"|"
    + (_Q + rb"(?:set-cookie|cookie|authorization)" + _Q + rb"\s*:\s*" + _Q + _VALUE)
    + rb"|"
    + _Q
    + rb"(?:access|refresh|id|session|csrf)_?token"
    + (_Q + rb"\s*:\s*" + _Q + _VALUE)
    + rb"|\bauthorization:\s*(?:bearer|basic)\s+[\w.+/=-]{8,}"
    + rb"|\b(?:set-)?cookie[:]\s*[\w.-]+=[^\s;]{8,}"
    + rb"|\beyJ[\w-]{10,}\.eyJ[\w-]{10,}\."
    + rb"|^[ \t]*(?:\w*token|password|\w*secret|api_?key)[ \t]*=[ \t]*[\"']"
    + rb"[^\"'\r\n]{8,}[\"']",
    re.MULTILINE,
)


class ArchiveError(Exception):
    """The archive cannot be made, proved or restored as asked."""


def _long(path: Path | str) -> str:
    text = os.path.abspath(path)
    if os.name == "nt" and not text.startswith("\\\\?\\"):
        return "\\\\?\\" + text
    return text


def _sha(path: Path | str) -> str:
    with open(_long(path), "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _json(path: Path, what: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise ArchiveError(f"{what} is unreadable: {path}") from error
    if not isinstance(value, dict):
        raise ArchiveError(f"{what} is not an object: {path}")
    return value


def _write_atomic(path: Path, value: Mapping[str, Any]) -> bytes:
    content = (json.dumps(value, indent=1, sort_keys=True) + "\n").encode()
    temporary = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    temporary.write_bytes(content)
    os.replace(temporary, path)
    return content


def _inside(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


# --------------------------------------------------------------------------- what goes in


def _named_paths(value: Any) -> Iterator[Path]:
    """Absolute paths that exist, among the strings of a JSON value (an ``@sha256`` pin is cut off)."""

    if isinstance(value, dict):
        for item in value.values():
            yield from _named_paths(item)
    elif isinstance(value, list):
        for item in value:
            yield from _named_paths(item)
    elif isinstance(value, str) and len(value) < 1024 and "\n" not in value:
        path = Path(re.sub(r"@[0-9a-f]{64}$", "", value))
        if path.is_absolute() and os.path.exists(_long(path)):
            yield path.resolve()


def sources_of(
    config_path: Path, extra: Sequence[Path] = (), allow_missing: Sequence[str] = ()
) -> dict[str, Path]:
    """Label to folder or file: everything the archive reads, no entry inside another."""

    config = _json(config_path, "run config")
    listed = [
        *config.get("scratch_roots", []),
        *config.get("archive_sources", []),
        *(
            [config["capture_evidence_root"]]
            if "capture_evidence_root" in config
            else []
        ),
        *map(str, extra),
    ]
    found = [Path(item).resolve() for item in listed]
    for path in found:
        if not path.is_dir():
            raise ArchiveError(f"archive source is not a folder: {path}")
    if not found:
        raise ArchiveError("the run config names no scratch_roots")
    elsewhere = [
        Path(str(config[key])).resolve()
        for key in (
            "source_workspace",
            "live_workspace",
            "repo_root",
            "replica_workspace",
        )
        if key in config
    ]
    documents: list[Any] = [{k: v for k, v in config.items() if k not in NOT_INPUTS}]
    documents += [
        _json(Path(str(config[key])), key)
        for key in REFERENCE_FILES
        if key in config and key not in allow_missing
    ]
    for path in _named_paths(documents):
        if any(_inside(path, root) or _inside(root, path) for root in elsewhere):
            continue  # governed data keeps its own copy; a workspace is never swept in
        if any(_inside(root, path) for root in found):
            continue  # a parent of a source, not an input of its own
        found.append(path)
    found.append(config_path.resolve())
    unique = sorted(set(found), key=lambda p: (len(p.parts), str(p)))
    kept: list[Path] = []
    for path in unique:
        if not any(_inside(path, root) for root in kept):
            kept.append(path)
    labels: dict[str, Path] = {}
    for path in kept:
        label = name = path.name or "root"
        number = 2
        while label.casefold() in {k.casefold() for k in labels} | {CACHE_LABEL}:
            label, number = f"{name}-{number}", number + 1
        labels[label] = path
    return labels


def files_of(
    root: Path, cycle: Path, links: list[str] | None = None
) -> Iterator[tuple[str, str, int]]:
    """(relative posix path, absolute path, size) of what one source contributes.

    A link is never followed; it is added to ``links`` so the receipt can name it."""

    if not root.is_dir():
        yield "", _long(root), os.stat(_long(root)).st_size
        return
    cycle_text = os.path.normcase(_long(cycle))
    stack: list[tuple[str, str, bool]] = [("", _long(root), False)]
    while stack:
        rel, current, everything = stack.pop()
        with os.scandir(current) as scan:
            entries = sorted(scan, key=lambda e: e.name)
        names = {entry.name for entry in entries}
        a_cycle = not everything and (
            DRIVER_STATE in names or os.path.normcase(current) == cycle_text
        )
        for entry in entries:
            info = os.lstat(entry.path)
            child = f"{rel}/{entry.name}" if rel else entry.name
            if (
                stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400
            ):
                if links is not None:
                    links.append(f"{root.name}/{child}")
                continue
            if stat.S_ISDIR(info.st_mode):
                if (
                    entry.name in SKIPPED_DIRS
                    or f"{entry.name}.provenance.json" in names
                ):
                    continue
                if not a_cycle or entry.name == "in":
                    stack.append((child, entry.path, everything or a_cycle))
            elif stat.S_ISREG(info.st_mode):
                if entry.name.endswith(".provenance.json"):
                    if entry.name.removesuffix(".provenance.json") in names:
                        continue
                if not a_cycle or entry.name.endswith(".json"):
                    yield child, entry.path, info.st_size


NAMED_FILE = re.compile(rb'"([A-Za-z]:(?:/|\\\\)[^"\r\n]{1,1000}|/[^"\r\n]{1,1000})"')
PROGRAMS = frozenset({".exe", ".dll", ".py", ".mjs", ".js", ".ps1", ".cmd", ".bat"})


def _paths_in(path: str) -> set[str]:
    with open(path, "rb") as handle:
        found = set(NAMED_FILE.findall(handle.read()))
    return {
        re.sub(r"@[0-9a-f]{64}$", "", item.decode("utf-8", "replace"))
        .replace("\\\\", "/")
        .replace("\\/", "/")
        for item in found
    }


def files_named_outside(
    files: Sequence[tuple[str, str, int]], covered: Sequence[Path]
) -> list[Path]:
    """Data files that archived JSON files name, that still exist and that nothing covers."""

    documents = [path for _shown, path, _size in files if path.endswith(".json")]
    with ThreadPoolExecutor(SHARDS) as pool:
        named = set().union(*pool.map(_paths_in, documents))
    return sorted(
        {
            path.resolve()
            for path in map(Path, named)
            if path.is_absolute()
            and path.suffix.lower() not in PROGRAMS
            and not any(_inside(path, root) for root in covered)
            and os.path.isfile(_long(path))
            and not any(_inside(path.resolve(), root) for root in covered)
        }
    )


# ------------------------------------------------------------------------------ login data


def holds_login(content: bytes) -> bool:
    """Whether bytes carry cookies, authorization headers or tokens, also inside gzip and zip files."""

    if LOGIN.search(content):
        return True
    try:
        if content[:2] == b"\x1f\x8b":
            return LOGIN.search(gzip.decompress(content)) is not None
        if content[:4] == b"PK\x03\x04":
            with zipfile.ZipFile(io.BytesIO(content)) as packed:
                return any(
                    LOGIN.search(packed.read(name)) for name in packed.namelist()
                )
    except (OSError, EOFError, zlib.error, zipfile.BadZipFile, RuntimeError) as error:
        raise ArchiveError(
            f"a compressed file cannot be checked for login data: {error}"
        )
    return False


def _governed_copies(workspace: Path | None, wanted: set[str]) -> dict[str, str]:
    """sha256 to workspace-relative path of the provider roots' own copies (object stores only)."""

    if workspace is None or not wanted:
        return {}
    found: dict[str, str] = {}
    for store in sorted(workspace.glob("data*/source-runs/*/artifacts/objects")):
        for sha in sorted(wanted - found.keys()):
            copy = store / sha[:2] / sha
            if os.path.isfile(_long(copy)) and _sha(copy) == sha:
                found[sha] = copy.relative_to(workspace).as_posix()
    return found


# ------------------------------------------------------------------------- store and prove


def _write_shard(
    target: str, objects: Sequence[tuple[str, str, str]], scan: bool
) -> tuple[list[str], list[str]]:
    """Write (sha256, path, shown name) into one zip; returns (stored, withheld for login data)."""

    stored, withheld = [], []
    with zipfile.ZipFile(target, "w", allowZip64=True) as packed:
        for sha, path, shown in objects:
            with open(path, "rb") as handle:
                content = handle.read()
            if hashlib.sha256(content).hexdigest() != sha:
                raise ArchiveError(f"{shown} changed while it was being archived")
            try:
                login = scan and holds_login(content)
            except ArchiveError as error:
                raise ArchiveError(f"{shown}: {error}") from error
            if login:
                withheld.append(sha)
                continue
            info = zipfile.ZipInfo(sha)
            info.compress_type = zipfile.ZIP_DEFLATED
            packed.writestr(info, content, compresslevel=1)
            stored.append(sha)
    return stored, withheld


def _prove_shard(path: str, expected: Sequence[str]) -> list[str]:
    """Problems found reading every object of one zip back."""

    try:
        with zipfile.ZipFile(path) as packed:
            names = packed.namelist()
            problems = [
                f"{name} differs"
                for name in names
                if hashlib.sha256(packed.read(name)).hexdigest() != name
            ]
    except (OSError, zlib.error, zipfile.BadZipFile) as error:
        return [f"{Path(path).name} is unreadable: {error}"]
    if sorted(names) != sorted(expected):
        problems.append(
            f"{Path(path).name} does not hold the objects the manifest lists"
        )
    return problems


def _shard_name(group: str, sha: str) -> str:
    return f"{group}-{int(sha[:8], 16) % SHARDS}.zip"


def _by_shard(group: str, shas: Sequence[str]) -> dict[str, list[str]]:
    shards: dict[str, list[str]] = {}
    for sha in sorted(shas):
        shards.setdefault(_shard_name(group, sha), []).append(sha)
    return shards


def verify(archive: Path) -> dict[str, Any]:
    """The manifest of an archive whose every stored byte was read back and matches."""

    manifest = _json(archive / MANIFEST, "archive manifest")
    if manifest.get("schema") != SCHEMA:
        raise ArchiveError(f"{archive} is not a {SCHEMA} archive")
    removed = (archive / CACHE_REMOVED).is_file()
    problems: list[str] = []
    jobs = []
    with ProcessPoolExecutor(SHARDS) as pool:
        for group in ("inputs", "cache"):
            if group == "cache" and removed:
                continue
            stored = {e["sha256"] for e in manifest[group] if not e.get("withheld")}
            for name, shas in _by_shard(group, sorted(stored)).items():
                jobs.append(pool.submit(_prove_shard, _long(archive / name), shas))
        for job in jobs:
            problems += job.result()
    if problems:
        raise ArchiveError(f"{archive}: " + "; ".join(problems[:5]))
    return manifest


def latest(archive_root: Path) -> Path:
    """The archive ``LATEST.json`` names, its manifest unchanged since the pointer was written."""

    pointer = _json(archive_root / LATEST, "latest-archive pointer")
    if pointer.get("schema") != LATEST_SCHEMA:
        raise ArchiveError(f"{archive_root / LATEST} is not a {LATEST_SCHEMA} pointer")
    name = str(pointer.get("archive"))
    if name != PurePosixPath(name).name or name in ("", ".", ".."):
        raise ArchiveError(f"{LATEST} names a path outside the archive root: {name}")
    archive = archive_root / name
    if _sha(archive / MANIFEST) != pointer.get("manifest_sha256"):
        raise ArchiveError(f"{archive / MANIFEST} is not the one {LATEST} names")
    return archive


# ---------------------------------------------------------------------------------- create


def _committed_release(commit_result: Path, coordination_root: Path) -> str:
    result = _json(commit_result, "commit result")
    pointer = _json(coordination_root / "CURRENT_RELEASE.json", "CURRENT_RELEASE")
    release_id = str(result.get("release_id"))
    if result.get("release_state") != "COMMITTED" or not re.fullmatch(
        r"[0-9a-f]{64}", release_id
    ):
        raise ArchiveError(f"{commit_result} records no committed release")
    if pointer.get("release_id") != release_id or pointer.get("state") != "COMMITTED":
        raise ArchiveError(f"release {release_id[:8]} is not the live release")
    return release_id


def _sealed_base(config: Mapping[str, Any], cycle: Path) -> Path:
    """This run's saved calculations as a sealed base; one sealed by an earlier attempt is proved."""

    base = cycle / "archive-cachebase"
    if base.exists():
        verify_cache_base(base)
        return base
    overlay, run = Path(str(config["retained_cache_root"])), Path(str(config["run"]))
    cold = not (overlay / release_cache_base.OVERLAY_MARKER).exists()
    promote_cache_base(
        overlay,
        base,
        release_cache_base.source_commit_of(run, overlay),
        cold_kinds=COLD_CACHE_KINDS if cold else None,
    )
    return base


def _hashed(files: Sequence[tuple[str, str, int]]) -> list[tuple[str, str, int, str]]:
    with ThreadPoolExecutor(SHARDS) as pool:
        shas = pool.map(lambda item: _sha(item[1]), files)
        return [(*item, sha) for item, sha in zip(files, shas, strict=True)]


def _store(
    group: str, files: Sequence[tuple[str, str, int, str]], staging: Path, scan: bool
) -> set[str]:
    """Write the unique objects of one group into ``staging``; returns those withheld."""

    first = {sha: (path, shown) for shown, path, _size, sha in reversed(files)}
    withheld: set[str] = set()
    with ProcessPoolExecutor(SHARDS) as pool:
        jobs = [
            pool.submit(
                _write_shard,
                _long(staging / name),
                [(sha, *first[sha]) for sha in shas],
                scan,
            )
            for name, shas in _by_shard(group, sorted(first)).items()
        ]
        for job in jobs:
            withheld |= set(job.result()[1])
    return withheld


def _drop_older_caches(archive_root: Path, keep: Path) -> list[str]:
    """Remove the saved calculations of older archives: only files their own manifests name."""

    dropped = []
    for manifest_path in sorted(archive_root.glob(f"*/{MANIFEST}")):
        archive = manifest_path.parent
        if archive == keep:
            continue
        manifest = _json(manifest_path, "archive manifest")
        if manifest.get("schema") != SCHEMA:
            continue
        names = [n for n in manifest["zips"] if n.startswith("cache-")]
        if not any((archive / n).exists() for n in names):
            continue
        _write_atomic(
            archive / CACHE_REMOVED,
            {
                "reason": "only the newest archive keeps saved calculations; they can be recalculated",
                "superseded_by": keep.name,
                "zips": names,
            },
        )
        for name in names:
            (archive / name).unlink(missing_ok=True)
        dropped.append(archive.name)
    return dropped


def create(
    config_path: Path,
    commit_result: Path,
    archive_root: Path,
    *,
    extra: Sequence[Path] = (),
    cache_base: Path | None = None,
    allow_missing: Sequence[str] = (),
) -> dict[str, Any]:
    config = _json(config_path, "run config")
    release_id = _committed_release(
        commit_result, Path(str(config["coordination_root"]))
    )
    cutoff = str(config["requested_as_of"])
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", cutoff):
        raise ArchiveError(f"requested_as_of is not a date: {cutoff}")
    cycle = Path(str(config["cycle"])).resolve()
    archive_root = archive_root.resolve()
    if _inside(archive_root, cycle):
        raise ArchiveError(
            "the archive root lies inside the cycle that will be deleted"
        )
    archive = archive_root / f"{cutoff}-{release_id[:12]}"
    if (archive / MANIFEST).is_file():
        manifest = verify(
            archive
        )  # an earlier attempt finished it; only the pointer may be missing
        if manifest["release_id"] != release_id:
            raise ArchiveError(f"{archive} belongs to another release")
    else:
        manifest = _build(
            config,
            config_path,
            cycle,
            archive,
            release_id,
            cutoff,
            extra,
            cache_base,
            allow_missing,
        )
    _write_atomic(
        archive_root / LATEST,
        {
            "archive": archive.name,
            "cutoff": cutoff,
            "manifest_sha256": _sha(archive / MANIFEST),
            "release_id": release_id,
            "schema": LATEST_SCHEMA,
        },
    )
    dropped = _drop_older_caches(archive_root, latest(archive_root))
    withheld = [e for e in manifest["inputs"] if e.get("withheld")]
    return {
        "archive": archive.name,
        "bytes": sum(z["bytes"] for z in manifest["zips"].values()),
        "cache_files": len(manifest["cache"]),
        "input_files": len(manifest["inputs"]),
        "links_not_followed": manifest["links_not_followed"],
        "missing": manifest["missing"],
        "older_caches_removed": dropped,
        "release_id": release_id,
        "schema": SCHEMA,
        "status": "VERIFIED",
        "withheld": len(withheld),
        "withheld_without_governed_copy": [
            e["path"] for e in withheld if "governed" not in e
        ],
    }


def _build(
    config: Mapping[str, Any],
    config_path: Path,
    cycle: Path,
    archive: Path,
    release_id: str,
    cutoff: str,
    extra: Sequence[Path],
    cache_base: Path | None,
    allow_missing: Sequence[str],
) -> dict[str, Any]:
    sources = sources_of(
        config_path, extra, allow_missing
    )  # refuses in seconds, before any hashing
    base = cache_base or _sealed_base(config, cycle)
    provenance = verify_cache_base(base)
    links: list[str] = []
    listed = [
        (f"{label}/{rel}" if rel else label, path, size)
        for label, root in sources.items()
        for rel, path, size in files_of(root, cycle, links)
    ]
    places = [*sources.values(), cycle]
    places += [
        Path(str(config[key])).resolve()
        for key in (
            "source_workspace",
            "live_workspace",
            "repo_root",
            "replica_workspace",
        )
        if key in config
    ]
    for number, path in enumerate(files_named_outside(listed, places), start=1):
        label = f"outside-{number}-{path.name}"
        sources[label] = path
        listed += [(label, p, size) for _rel, p, size in files_of(path, cycle)]
    inputs = _hashed(listed)
    cached = _hashed(
        [
            (f"{CACHE_LABEL}/{rel}", path, size)
            for rel, path, size in files_of(base, cycle)
        ]
        + [
            (
                PROVENANCE,
                _long(base.with_name(base.name + ".provenance.json")),
                base.with_name(base.name + ".provenance.json").stat().st_size,
            )
        ]
    )
    if len(cached) != provenance["manifest"]["files"] + 1:
        raise ArchiveError("the sealed base holds files that would not be archived")
    staging = cycle / "archive-staging"
    if staging.exists():
        shutil.rmtree(_long(staging))
    staging.mkdir(parents=True)
    withheld = _store("inputs", inputs, staging, scan=True)
    _store("cache", cached, staging, scan=False)
    workspace = config.get("source_workspace")
    governed = _governed_copies(Path(str(workspace)) if workspace else None, withheld)

    def row(shown: str, size: int, sha: str) -> dict[str, Any]:
        entry: dict[str, Any] = {"path": shown, "sha256": sha, "size": size}
        if sha in withheld:
            entry["withheld"] = "login data"
            if sha in governed:
                entry["governed"] = governed[sha]
        return entry

    archive.mkdir(parents=True, exist_ok=True)
    zips: dict[str, dict[str, Any]] = {}
    for built in sorted(staging.glob("*.zip")):
        target = archive / built.name
        shutil.copyfile(_long(built), _long(target))
        sha = _sha(built)
        if _sha(target) != sha:
            raise ArchiveError(f"{target} differs from what was built")
        zips[built.name] = {"bytes": built.stat().st_size, "sha256": sha}
    manifest = {
        "cache": [row(s, n, h) for s, _p, n, h in cached],
        "code_commit": config.get("code_commit"),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "cutoff": cutoff,
        "inputs": [row(s, n, h) for s, _p, n, h in sorted(inputs, key=lambda i: i[0])],
        "links_not_followed": sorted(links),
        "missing": sorted(allow_missing),
        "release_id": release_id,
        "run_config": next(
            s
            for s, p, _n, _h in inputs
            if Path(p) == Path(_long(config_path.resolve()))
        ),
        "schema": SCHEMA,
        "sources": {label: root.as_posix() for label, root in sources.items()},
        "zips": zips,
    }
    pending = archive / (MANIFEST + ".pending")
    pending.write_bytes(
        (json.dumps(manifest, indent=0, sort_keys=True) + "\n").encode()
    )
    problems: list[str] = []
    with ProcessPoolExecutor(SHARDS) as pool:
        jobs = [
            pool.submit(_prove_shard, _long(archive / name), shas)
            for group, rows in (("inputs", inputs), ("cache", cached))
            for name, shas in _by_shard(
                group,
                sorted(
                    {r[3] for r in rows} - (withheld if group == "inputs" else set())
                ),
            ).items()
        ]
        for job in jobs:
            problems += job.result()
    if problems:
        raise ArchiveError("; ".join(problems[:5]))
    os.replace(pending, archive / MANIFEST)
    shutil.rmtree(_long(staging))
    return manifest


# --------------------------------------------------------------------------------- restore


def _restore_entries(
    archive: Path,
    group: str,
    pairs: Sequence[tuple[Mapping[str, Any], Path]],
    workspace: Path | None,
) -> list[str]:
    """Write each entry to its target and check it; returns the withheld paths it could not find."""

    local = threading.local()
    opened: list[zipfile.ZipFile] = []

    def read(sha: str) -> bytes:
        zips: dict[str, zipfile.ZipFile] = local.__dict__.setdefault("zips", {})
        name = _shard_name(group, sha)
        if name not in zips:
            zips[name] = zipfile.ZipFile(_long(archive / name))
            opened.append(zips[name])
        return zips[name].read(sha)

    def one(pair: tuple[Mapping[str, Any], Path]) -> str | None:
        entry, target = pair
        if entry.get("withheld"):
            if workspace is None or "governed" not in entry:
                return str(entry["path"])
            with open(_long(workspace / entry["governed"]), "rb") as handle:
                content = handle.read()
        else:
            content = read(entry["sha256"])
        if hashlib.sha256(content).hexdigest() != entry["sha256"]:
            raise ArchiveError(f"{entry['path']} does not match its sha256")
        os.makedirs(os.path.dirname(_long(target)), exist_ok=True)
        with open(_long(target), "xb") as handle:
            handle.write(content)
        return None

    try:
        with ThreadPoolExecutor(SHARDS) as pool:
            return [missing for missing in pool.map(one, pairs) if missing]
    finally:
        for item in opened:
            item.close()


def _empty(path: Path) -> None:
    if os.path.lexists(path) and (not path.is_dir() or any(path.iterdir())):
        raise ArchiveError(f"restore target already holds something: {path}")


def _target(root: Path, shown: str) -> Path:
    parts = PurePosixPath(shown).parts
    if any(part in ("..", "/") or ":" in part or "\\" in part for part in parts):
        raise ArchiveError(f"unsafe path in the manifest: {shown}")
    return root.joinpath(*parts)


def restore(
    archive: Path,
    *,
    dest: Path | None = None,
    original: bool = False,
    cache_base: Path | None = None,
    workspace: Path | None = None,
) -> dict[str, Any]:
    manifest = _json(archive / MANIFEST, "archive manifest")
    if manifest.get("schema") != SCHEMA:
        raise ArchiveError(f"{archive} is not a {SCHEMA} archive")
    out: dict[str, Any] = {
        "archive": archive.name,
        "release_id": manifest["release_id"],
    }
    if cache_base is not None:
        if (archive / CACHE_REMOVED).exists():
            raise ArchiveError(
                f"{archive.name} no longer keeps saved calculations; use the newest archive"
            )
        beside = cache_base.with_name(cache_base.name + ".provenance.json")
        for path in (cache_base, beside):
            _empty(path)
        pairs = [
            (
                e,
                beside
                if e["path"] == PROVENANCE
                else _target(cache_base, e["path"].removeprefix(CACHE_LABEL + "/")),
            )
            for e in manifest["cache"]
        ]
        _restore_entries(archive, "cache", pairs, None)
        verify_cache_base(cache_base)
        out["cache_files"] = len(pairs) - 1
    if dest is not None or original:
        roots = {
            label: Path(source) if dest is None else dest / label
            for label, source in manifest["sources"].items()
        }
        for root in roots.values():
            _empty(root)
        pairs = []
        for e in manifest["inputs"]:
            label, _, rel = e["path"].partition("/")
            pairs.append((e, _target(roots[label], rel) if rel else roots[label]))
        out["not_restored"] = _restore_entries(archive, "inputs", pairs, workspace)
        out["input_files"] = len(pairs) - len(out["not_restored"])
    return out


def predecessor_run(
    archive_root: Path, name: str | None, *, restore_into: Path | None
) -> str:
    """The run config of an archived release, at its recorded place.

    Scratch is swept, the archive is not: with ``restore_into`` (the governed workspace) every
    archived input file that is missing from its recorded place is written back first.
    """

    name = name or _json(archive_root / LATEST, "latest archive")["archive"]
    archive = archive_root / name
    manifest = _json(archive / MANIFEST, "archive manifest")
    label, _, rel = manifest["run_config"].partition("/")
    run_config = _target(Path(manifest["sources"][label]), rel)
    if restore_into is not None:
        pairs = []
        for entry in manifest["inputs"]:
            root_label, _, inner = entry["path"].partition("/")
            root = Path(manifest["sources"][root_label])
            target = _target(root, inner) if inner else root
            if not os.path.exists(_long(target)):
                pairs.append((entry, target))
        lost = _restore_entries(archive, "inputs", pairs, restore_into)
        if pairs:
            print(f"restored {len(pairs) - len(lost)} files of {name}", flush=True)
        if lost:
            raise ArchiveError(f"{name}: cannot restore {len(lost)}: {lost[:3]}")
    if not run_config.is_file():
        raise ArchiveError(f"{name}: {run_config} is missing")
    return run_config.as_posix()


# ------------------------------------------------------------------------------------ main


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create", help="archive the release that was just committed")
    c.add_argument("--config", type=Path, required=True)
    c.add_argument("--commit-result", type=Path, required=True)
    c.add_argument("--archive-root", type=Path, required=True)
    c.add_argument("--source", type=Path, action="append", default=[])
    c.add_argument(
        "--sealed-base", type=Path, help="use this sealed base, not the run's own cache"
    )
    c.add_argument(
        "--allow-missing",
        action="append",
        default=[],
        choices=REFERENCE_FILES,
        help="accept that this file the config names is lost; the archive records it",
    )
    c.add_argument("--out", type=Path, help="write the receipt here")
    for name in ("verify", "restore"):
        p = sub.add_parser(name)
        p.add_argument("--archive-root", type=Path, required=True)
        p.add_argument("--archive", help="an older archive's name (default: LATEST)")
        if name == "restore":
            p.add_argument("--cache-base", type=Path)
            where = p.add_mutually_exclusive_group()
            where.add_argument("--dest", type=Path)
            where.add_argument(
                "--original", action="store_true", help="write to the recorded folders"
            )
            p.add_argument("--workspace", type=Path, help="holds the governed copies")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    a = parser.parse_args(argv)
    if a.command == "restore" and not (a.cache_base or a.dest or a.original):
        parser.error("restore needs --cache-base, --dest or --original")
    try:
        if a.command == "create":
            out = create(
                a.config,
                a.commit_result,
                a.archive_root,
                extra=a.source,
                cache_base=a.sealed_base,
                allow_missing=a.allow_missing,
            )
            if a.out:
                _write_atomic(a.out, out)
        else:
            root = a.archive_root.resolve()
            archive = root / a.archive if a.archive else latest(root)
            if archive.parent != root:
                raise ArchiveError(f"--archive is a name under {root}, not a path")
            if a.command == "verify":
                manifest = verify(archive)
                out = {
                    "archive": archive.name,
                    "cache_kept": not (archive / CACHE_REMOVED).exists(),
                    "input_files": len(manifest["inputs"]),
                    "release_id": manifest["release_id"],
                    "status": "VERIFIED",
                }
            else:
                out = restore(
                    archive,
                    dest=a.dest,
                    original=a.original,
                    cache_base=a.cache_base,
                    workspace=a.workspace,
                )
    except (ArchiveError, CacheBaseError, OSError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    print(json.dumps(out, sort_keys=True))
    if out.get("not_restored"):
        print(f"not restored: {len(out['not_restored'])} file(s)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
