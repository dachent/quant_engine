"""The release record of what a release read, and the gate the next refresh passes through it.

Starts from the release archive's run config and follows every reference mechanically: a path, a file name beside
the referring document, a directory's own files, or a sha256 (which also reads SHA256SUMS files and generation
manifests).  Only files the archive holds count.  Each read file is matched against the items of
``contracts/capture-sources-v1.json``; a pattern no item matches has no capture source.

``files`` in the required list names a producer for every distinct content the release read: carried unchanged
from the previous release, a capture download, a release driver stage output, or a repository command listed in
``contracts/release-producers-v1.json``.  Anything else is ``unknown`` and warned about by name; it stops nothing.

``record`` is the release driver's stage after ``archive``: it writes the required list and the capture
inventory beside the committed release's archive.  ``tools/capture_refresh.py`` calls ``check`` before anything else.
"""

from __future__ import annotations

import argparse
import collections
from collections.abc import Sequence
import fnmatch
import json
from pathlib import Path, PurePosixPath
import re
import sys
import zipfile

try:  # run as a script or imported as ``tools.capture_required_list``
    import capture_inventory
    import release_archive
except ImportError:  # pragma: no cover
    from tools import capture_inventory, release_archive

REPO = Path(__file__).resolve().parents[1]
CONTRACT = REPO / "contracts" / "capture-sources-v1.json"
PRODUCERS = REPO / "contracts" / "release-producers-v1.json"
STAGES = REPO / "ops" / "mvp2-release" / "release-stages.json"
TEXT = (".json", ".txt", ".csv", ".md")
MAX_DOCUMENT = 8 * 1024 * 1024
MAX_DIRECTORY = 200  # a larger directory is a data root, not one input
REQUIRED = "capture-required-list.json"
INVENTORY = "capture-inventory.json"
# records a tool writes about downloads, never downloads themselves
RECORDS = (
    "SHA256SUMS.txt",
    "generation.json",
    "capture-manifest.json",
    "*.parquet",
    "*.manifest.json",
)
_SHA = re.compile(r"\b[0-9a-f]{64}\b")
_STRING = re.compile(r'"((?:[^"\\\n]|\\.){3,400})"')
_NAME = re.compile(r"[\w.() -]+\.(?:json|csv|txt|xlsx|html|har|xml|body|pdf|zip)\b")


def _suffixes(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[i:]) for i in range(len(parts) - 1)]


class Archive:
    def __init__(self, root: Path) -> None:
        self.manifest = json.loads((root / "manifest.json").read_bytes())
        self.entries = {e["path"]: e["sha256"] for e in self.manifest["inputs"]}
        self.zips = [zipfile.ZipFile(p) for p in sorted(root.glob("inputs-*.zip"))]
        self.members = {n: z for z in self.zips for n in z.namelist()}
        self.by_sha: dict[str, list[str]] = collections.defaultdict(list)
        self.by_suffix: dict[str, list[str]] = collections.defaultdict(list)
        self.by_parent: dict[str, list[str]] = collections.defaultdict(list)
        for path, sha in self.entries.items():
            self.by_sha[sha].append(path)
            self.by_parent[str(PurePosixPath(path).parent)].append(path)
            for suffix in _suffixes(path):
                self.by_suffix[suffix].append(path)

    def text(self, path: str) -> str:
        """The bytes of one archived file; the zips name their members by content hash."""

        name = self.entries.get(path, "")
        member = self.members.get(name)
        if member is None or member.getinfo(name).file_size > MAX_DOCUMENT:
            return ""
        return member.read(name).decode("utf-8", errors="replace")


def _capture_folders() -> set[str]:
    return {s["source_id"] for s in json.loads(CONTRACT.read_bytes())["sources"]}


def references(archive: Archive, document: str, text: str) -> set[str]:
    """The archived files ``document`` names."""

    found: set[str] = set()
    parent = str(PurePosixPath(document).parent)
    captures = _capture_folders()
    for sha in set(_SHA.findall(text)):
        # identical copies (retry folders) are one input: the nearest, then the download
        copies = archive.by_sha.get(sha)
        if copies:
            found.add(
                min(
                    copies,
                    key=lambda p: (
                        str(PurePosixPath(p).parent) != parent,
                        not captures & set(p.split("/")[:-1]),
                        len(p),
                        p,
                    ),
                )
            )
    strings = {m.replace("\\\\", "/").replace("\\", "/") for m in _STRING.findall(text)}
    strings |= set(_NAME.findall(text))
    for value in strings:
        value = value.split("@")[0]
        value = value.split("world:", 1)[-1]
        value = re.sub(r"^[A-Za-z]:/(?:Dev/scratch/)?", "", value).strip("/ ")
        if not value:
            continue
        beside = f"{parent}/{value}"
        if beside in archive.entries:
            found.add(beside)
        elif "/" in value:
            hits = archive.by_suffix.get(value, ())
            if len(hits) <= 5:
                found.update(hits)
            for key, files in ((value, archive.by_parent.get(value)),):
                if files is None:
                    matches = [p for p in archive.by_parent if p.endswith(f"/{key}")]
                    files = archive.by_parent[matches[0]] if len(matches) == 1 else []
                if len(files) <= MAX_DIRECTORY:
                    found.update(files)
    found.discard(document)
    return found


def read_set(archive: Archive) -> dict[str, str]:
    """``{file: first document that names it}``, from the run config outwards."""

    start = archive.manifest["run_config"]
    seen = {start: ""}
    queue = [start]
    while queue:
        document = queue.pop(0)
        if not document.lower().endswith(TEXT):
            continue
        for found in sorted(references(archive, document, archive.text(document))):
            if found not in seen:
                seen[found] = document
                queue.append(found)
    return seen


def provider(path: str) -> str:
    lower = path.lower()
    labels = json.loads(CONTRACT.read_bytes())["provider_labels"]
    return next((p.rstrip("_") for p in labels if p in lower), "other")


def pattern(name: str) -> str:
    name = re.sub(r"[0-9a-f]{8,}", "*", name)
    return re.sub(r"\d+", "*", name)


def report(read: dict[str, str], contract: dict) -> list[dict]:
    """The read files by provider and name pattern, each with the contract item that downloads it (or None)."""

    items = [
        (f"{s['source_id']}:{i['id']}", i["file"])
        for s in contract["sources"]
        for i in s.get("items", ())
    ]
    produces = {s["source_id"]: s.get("produces", ()) for s in contract["sources"]}
    groups: dict[tuple[str, str, str | None, bool], list[str]] = (
        collections.defaultdict(list)
    )
    for path in read:
        name = PurePosixPath(path).name
        if any(fnmatch.fnmatchcase(name, g) for g in RECORDS):
            continue
        source = next(
            (i for i, g in items if fnmatch.fnmatchcase(f"/{path}", f"*/{g}")), None
        )
        # a download is a file in a capture folder, which is named for its source
        folder = next(
            (p for p in PurePosixPath(path).parts[:-1] if p in produces), None
        )
        if source is None and folder:
            if any(fnmatch.fnmatchcase(name, g) for g in produces[folder]):
                source = f"{folder}:run"
        groups[provider(path), pattern(name), source, folder is not None].append(path)
    return [
        {
            "provider": who,
            "pattern": what,
            "source": source,
            "captured": captured,
            "count": len(paths),
            "example": sorted(paths)[0],
            "named_by": read[sorted(paths)[0]],
        }
        for (who, what, source, captured), paths in sorted(
            groups.items(), key=lambda g: (g[0][0], g[0][1], g[0][2] or "", g[0][3])
        )
    ]


def _download(path: str, contract: dict) -> str | None:
    """``source:item`` when the path is a download the capture contract repeats."""

    parts = PurePosixPath(path).parts
    for source in contract["sources"]:
        who = source["source_id"]
        for item in source.get("items", ()):
            if fnmatch.fnmatchcase(f"/{path}", f"*/{item['file']}"):
                return f"{who}:{item['id']}"
        if who in parts[:-1] and any(
            fnmatch.fnmatchcase(parts[-1], g) for g in source.get("produces", ())
        ):
            return f"{who}:run"
    return None


def _stage_outputs(stages: dict) -> list[tuple[str, str]]:
    """``(path glob, stage id)`` for the stage outputs that lie in a cycle folder."""

    found = []
    paths = stages.get("paths", {})
    for stage in stages["stages"]:
        for output in stage.get("outputs", ()):
            for _ in range(3):
                for name, value in paths.items():
                    output = output.replace("{" + name + "}", value)
            if output.startswith("{cycle}/") and "{" not in output[8:]:
                found.append((f"world/*/{output[8:]}", stage["id"]))
    return found


def _under(paths: Sequence[str], glob: str) -> bool:
    """The glob from the start of a path, or below the label of an archived scratch folder."""

    return any(
        fnmatch.fnmatchcase(p, glob) or fnmatch.fnmatchcase(p, f"*/{glob}")
        for p in paths
    )


def producer(
    paths: Sequence[str], contract: dict, stages: dict, registry: dict
) -> dict[str, str]:
    """What makes the content held at ``paths`` (copies of one file)."""

    for path in sorted(paths):
        source = _download(path, contract)
        if source:
            return {"kind": "capture", "source": source}
    for glob, stage in _stage_outputs(stages):
        if _under(paths, glob):
            return {"kind": "driver-stage", "stage": stage}
    for rule in registry["producers"]:
        if _under(paths, rule["path"]):
            if "external" in rule:
                return {"kind": "external", "script": rule["external"]}
            return {"kind": "command", "tool": rule["tool"]}
    return {"kind": "unknown"}


def _earlier(archive_root: Path, manifest: dict) -> list[dict]:
    """Manifests of the releases before this one, newest first."""

    found = []
    for path in archive_root.glob("*/manifest.json"):
        other = json.loads(path.read_bytes())
        if other.get("cutoff", "") < manifest["cutoff"]:
            found.append(other)
    return sorted(found, key=lambda m: (m["cutoff"], m.get("created_at", "")))[::-1]


def producers(
    archive: Archive, read: dict[str, str], earlier: list[dict]
) -> list[dict]:
    """One row per distinct content the release read, none left out."""

    rules = [json.loads(p.read_bytes()) for p in (CONTRACT, STAGES, PRODUCERS)]
    history = []
    for manifest in earlier:
        held: dict[str, list[str]] = collections.defaultdict(list)
        for entry in manifest["inputs"]:
            held[entry["sha256"]].append(entry["path"])
        history.append((manifest["release_id"], held))
    rows: dict[str, dict] = {}
    for path in sorted(read, key=lambda p: (len(p), p)):
        sha = archive.entries[path]
        if sha in rows:
            continue
        if history and sha in history[0][1]:
            # unchanged: say who made it, looking as far back as it takes
            made = {"kind": "unknown"}
            for _release, held in history:
                if sha not in held or made["kind"] != "unknown":
                    break
                made = producer(held[sha], *rules)
            if made["kind"] == "unknown":
                made = producer(archive.by_sha[sha], *rules)
            made = {"kind": "carried", "release_id": history[0][0], "producer": made}
        else:
            made = producer(archive.by_sha[sha], *rules)
        rows[sha] = {"path": path, "sha256": sha, "producer": made}
    return sorted(rows.values(), key=lambda r: r["path"])


def _unknown(files: list[dict]) -> list[str]:
    return [
        f["path"]
        for f in files
        if f["producer"].get("producer", f["producer"])["kind"] == "unknown"
    ]


def derive(archive_root: Path, contract: Path = CONTRACT) -> dict:
    """The required list of the newest archived release."""

    archive = Archive(release_archive.latest(archive_root))
    read = read_set(archive)
    return {
        "release_id": archive.manifest["release_id"],
        "cutoff": archive.manifest["cutoff"],
        "read_files": len(read),
        "entries": report(read, json.loads(contract.read_bytes())),
        "files": producers(archive, read, _earlier(archive_root, archive.manifest)),
    }


def record(config: Path, archive_root: Path) -> Path:
    """Write the required list and the capture inventory beside the archive of the committed release."""

    archive = release_archive.latest(archive_root)
    evidence = Path(json.loads(config.read_bytes())["capture_evidence_root"])
    inventory = {
        d.name: capture_inventory.inventory(d)
        for d in sorted(evidence.iterdir())
        if d.is_dir()
    }
    for name, value in ((INVENTORY, inventory), (REQUIRED, derive(archive_root))):
        if name == REQUIRED:
            # said now, while the run is at hand, not when the next refresh is refused
            for line in _lines(_orphans(value["entries"])):
                print(f"WARNING no capture source: {line}", file=sys.stderr)
            for name_read in _unknown(value.get("files", [])):
                print(f"WARNING no producer (UNKNOWN): {name_read}", file=sys.stderr)
        data = json.dumps(value, indent=1, sort_keys=True).encode()
        path = archive / name
        # a resumed stage that derives the same bytes completes; other bytes are refused
        if not path.exists():
            path.write_bytes(data)
        elif path.read_bytes() != data:
            raise OSError(f"{path} holds another record")
    return archive / REQUIRED


def _orphans(entries: list[dict]) -> list[dict]:
    """Downloads the next refresh would not know how to repeat."""

    return [e for e in entries if not e["source"] and e.get("captured", True)]


def _lines(entries: list[dict]) -> list[str]:
    return [f"{e['provider']}  {e['pattern']}  ({e['count']})" for e in entries]


class GateError(Exception):
    """The next refresh must not start."""


def check(data_root: Path) -> Path:
    """The capture inventory of the last published release, or a refusal."""

    if data_root is None:
        raise GateError("--data-root is required: it holds the last release's record")
    pointer = data_root / "dataPortfolio" / "releases-refresh-2026"
    try:
        published = json.loads((pointer / "CURRENT_RELEASE.json").read_bytes())
        archive = release_archive.latest(data_root / "evidence" / "release-archives")
        required = json.loads((archive / REQUIRED).read_bytes())
        json.loads((archive / INVENTORY).read_bytes())
    except (OSError, ValueError, release_archive.ArchiveError) as exc:
        raise GateError(f"no required list for the last release: {exc}") from exc
    if required["release_id"] != published["release_id"]:
        raise GateError(
            "the required list is older than the last published release "
            f"{published['release_id'][:12]}"
        )
    unsourced = [e for e in required["entries"] if not e["source"]]
    orphans = _orphans(required["entries"])
    # outside a capture folder, build outputs and carried history cannot be told apart
    if len(unsourced) > len(orphans):
        print(
            f"WARNING {len(unsourced) - len(orphans)} file patterns the last release read "
            f"from outside a capture folder have no capture source: {archive / REQUIRED}",
            file=sys.stderr,
        )
    if orphans:
        lines = [f"  {line}" for line in _lines(orphans)]
        raise GateError(
            f"{len(orphans)} required entries have no capture source:\n"
            + "\n".join(lines)
        )
    return archive / INVENTORY


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    cmd = commands.add_parser("record", help="the release driver's post-commit stage")
    cmd.add_argument("--config", type=Path, required=True)
    cmd.add_argument("--archive-root", type=Path, required=True)
    cmd = commands.add_parser(
        "replay", help="derive from an existing archive, write nothing there"
    )
    cmd.add_argument("--archive-root", type=Path, required=True)
    cmd.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "record":
            print(record(args.config, args.archive_root))
        else:
            with args.out.open("x", encoding="utf-8", newline="\n") as handle:
                json.dump(derive(args.archive_root), handle, indent=1)
    except (release_archive.ArchiveError, OSError, ValueError) as exc:
        print(f"capture-required-list: FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
