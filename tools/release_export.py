"""Write the one export zip of a committed release, and prove the panel lost nothing.

``create`` runs as the ``export`` stage of the release graph, after ``archive``. The zip holds:

``inputs/``        every file the release archive holds (provider captures, statements, market,
                   factor and benchmark series, backtests, calculation inputs)
``governed/``      raw provider captures kept in the data root that the ledger and provider
                   generations name
``generations/``   every published output: report, panel data and QA images, ledger, baseline,
                   decomposition, correlation, weekly returns and provider generations
``tables/``        the same numbers as Parquet and CSV (``DATA-DICTIONARY.md`` describes them)
``code.json``      the code commit; ``MANIFEST.json`` and ``SHA256SUMS.txt`` list every member

A file that holds website login data is never copied; ``MANIFEST.json`` lists it under
``withheld``. ``verify`` re-reads every member and proves the panel's data is all inside.

Exit 0 on success, 1 on a refusal (named on stderr), 2 on usage errors.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping, Sequence
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any
import zipfile

from quant_engine.core import canonical_json_bytes

import release_archive as archive
from panel_display_form import drop_keys, export_name
import release_export_tables

SCHEMA = "qe-release-export/1"
EXPORTS = "exports"
_SHA = re.compile(rb"\b[0-9a-f]{64}\b")
_STORED = frozenset({".zip", ".png", ".jpg", ".parquet", ".gz", ".xlsx", ".pdf"})
_REPORT = "portfolio-report-data.json"
# Documents that become tables: (root id, file). The report and dashboard repeat the
# decomposition fits, which come from their own generations instead.
_TABLE_FILES = (
    "portfolio-report-data.json",
    "data/dashboard_data.json",
    "provider-ledger.json",
    "portfolio-baseline.json",
    "decomposition.json",
    "correlation.json",
    "weekly-returns.json",
)


class ExportError(Exception):
    """The export cannot be made or proved complete."""


def _bytes(path: Path) -> bytes:
    with open(archive._long(path), "rb") as handle:
        return handle.read()


def _files(root: Path) -> list[tuple[str, Path]]:
    """Every file of one named folder, by relative posix path."""

    found = []
    for folder, _dirs, names in os.walk(archive._long(root)):
        for name in names:
            path = Path(folder) / name
            found.append((path.relative_to(archive._long(root)).as_posix(), path))
    return sorted(found)


class _Writer:
    """Members of the zip, each content stored once; login data is never stored."""

    def __init__(self, packed: zipfile.ZipFile) -> None:
        self.packed = packed
        self.members: list[dict[str, Any]] = []
        self.stored: dict[str, str] = {}
        self.withheld: list[str] = []

    def add(self, name: str, content: bytes, *, scan: bool = True) -> None:
        sha = hashlib.sha256(content).hexdigest()
        entry = {"path": name, "sha256": sha, "size": len(content)}
        if sha in self.stored:
            entry["stored_as"] = self.stored[sha]
        elif scan and archive.holds_login(content):
            self.withheld.append(name)
            return
        else:
            info = zipfile.ZipInfo(name)
            info.compress_type = (
                zipfile.ZIP_STORED
                if Path(name).suffix.lower() in _STORED
                else zipfile.ZIP_DEFLATED
            )
            self.packed.writestr(info, content, compresslevel=1)
            self.stored[sha] = name
        self.members.append(entry)


def _generations(spec: Mapping[str, Any], config: Mapping[str, Any]) -> dict[str, Path]:
    """Node name to the folder of each generation the release publishes."""

    found = {}
    for node in spec["nodes"]:
        if "source_dir" not in node:
            continue  # a check or commit step publishes nothing
        name = str(node["node_id"]).removeprefix("publish-")
        source = Path(str(node["source_dir"]))
        if not source.is_dir():  # the cycle folder is gone: read the published copy
            root = Path(str(config["authority_roots"][node["root_id"]]))
            source = root / "generations" / str(node["generation_id"])
        if not source.is_dir():
            raise ExportError(
                f"{name}: generation {node['generation_id']} is not on disk"
            )
        found[name] = source
    return found


def _governed(
    documents: Sequence[Path], workspace: Path
) -> tuple[dict[str, Path], int]:
    """Data-root captures those documents name, by path or sha256; and the sha256s not found."""

    wanted: set[str] = set()
    named: set[Path] = set()
    for document in documents:
        content = _bytes(document)
        wanted |= {item.decode() for item in _SHA.findall(content)}
        named |= {Path(item) for item in archive._paths_in(archive._long(document))}
    inside = {
        path.resolve().relative_to(workspace.resolve()).as_posix(): path
        for path in named
        if path.is_absolute()
        and path.suffix.lower() not in archive.PROGRAMS
        and os.path.isfile(archive._long(path))
        and archive._inside(path.resolve(), workspace.resolve())
    }
    copies = archive._governed_copies(workspace, wanted)
    inside.update({relative: workspace / relative for relative in copies.values()})
    return inside, len(wanted) - len(copies)


def _inputs(writer: _Writer, source: Path) -> list[str]:
    """The release archive's input files; returns the paths it withheld as login data."""

    manifest = archive._json(source / archive.MANIFEST, "archive manifest")
    withheld = []
    opened: dict[str, zipfile.ZipFile] = {}
    try:
        for entry in manifest["inputs"]:
            if entry.get("withheld"):
                withheld.append("inputs/" + entry["path"])
                continue
            shard = archive._shard_name("inputs", entry["sha256"])
            if shard not in opened:
                opened[shard] = zipfile.ZipFile(archive._long(source / shard))
            content = opened[shard].read(entry["sha256"])
            if hashlib.sha256(content).hexdigest() != entry["sha256"]:
                raise ExportError(f"{entry['path']} differs from the release archive")
            # the archive already refused login data
            writer.add("inputs/" + entry["path"], content, scan=False)
    finally:
        for handle in opened.values():
            handle.close()
    return withheld


def _tables(writer: _Writer, generations: Mapping[str, Path]) -> str:
    """Add every table; returns the data dictionary."""

    lines = [
        "# Data dictionary",
        "",
        "`tables/<output>/<JSON path>` as `.parquet` and `.csv`. `key1`, `key2` are the data keys",
        "(id, date, mode, factor) on the path; `c0`, `c1` are the positions of a pair such as",
        "(date, value). Decimal strings are parsed to float64; the source JSON keeps them exactly.",
        "",
    ]
    for node, folder in sorted(generations.items()):
        for relative in _TABLE_FILES:
            if not (folder / relative).is_file():
                continue
            document = json.loads(_bytes(folder / relative))
            document.pop("decomposition_lenses", None)
            for path, table in sorted(
                release_export_tables.tables_of(document).items()
            ):
                parquet, text, columns = release_export_tables.encode(table)
                stem = f"tables/{node}/{path}"
                writer.add(stem + ".parquet", parquet, scan=False)
                writer.add(stem + ".csv", text)
                lines += [
                    f"## {stem}",
                    f"Source `generations/{node}/{relative}`, {table['rows']} rows.",
                    ", ".join(f"`{name}` {kind}" for name, kind in columns),
                    "",
                ]
    return "\n".join(lines)


def _readme(cutoff: str, release_id: str) -> str:
    return f"""# quant_engine export, cutoff {cutoff}

Release `{release_id}`. Real portfolio data: do not publish. No website login data is included.

- `tables/` analysis-ready Parquet and CSV; start with `DATA-DICTIONARY.md`.
  Positions, transactions, flows and NAV: `tables/provider-ledger/`.
  Allocations and capital: `tables/portfolio-baseline/` and `tables/portfolio-report/`.
  Daily strategy, account and benchmark series: `tables/portfolio-panel/` and `tables/weekly-returns/`.
  Fit inputs and results by factor lens: `tables/<lens>/`.
- `generations/` every published output as the release wrote it (JSON, QA images).
- `inputs/` and `governed/` raw captures and calculation inputs, as archived.
- `code.json` the code commit that built it.

`MANIFEST.json` lists every file with its sha256. Equal files are stored once: an entry with
`stored_as` is read from that member.
"""


def create(
    config_path: Path,
    spec_path: Path,
    archive_root: Path,
    *,
    out_dir: Path | None = None,
) -> dict[str, Any]:
    config = archive._json(config_path, "run config")
    spec = archive._json(spec_path, "production spec")
    source = archive.latest(archive_root.resolve())
    manifest = archive._json(source / archive.MANIFEST, "archive manifest")
    cutoff = str(config["requested_as_of"])
    if manifest["cutoff"] != cutoff:
        raise ExportError(
            f"the newest archive is for {manifest['cutoff']}, not {cutoff}"
        )
    generations = _generations(spec, config)
    report = generations["portfolio-report"] / _REPORT
    report_sha = archive._sha(report)
    panel = generations["portfolio-panel"]
    workspace = Path(str(config["source_workspace"]))
    if out_dir is None:
        out_dir = (
            Path(str(config["authority_roots"]["portfolio-panel"])).parent / EXPORTS
        )
    name = export_name(cutoff, report_sha)
    staging = Path(str(config["cycle"])) / "export-staging"
    os.makedirs(archive._long(staging), exist_ok=True)
    built = staging / name
    documents = [
        path
        for node, folder in generations.items()
        if node.startswith("provider-")
        for relative, path in _files(folder)
        if relative.endswith(".json")
    ]
    governed, unresolved = _governed(documents, workspace)
    with zipfile.ZipFile(archive._long(built), "w", allowZip64=True) as packed:
        writer = _Writer(packed)
        withheld = _inputs(writer, source)
        for relative, path in sorted(governed.items()):
            writer.add("governed/" + relative, _bytes(path))
        for node, folder in sorted(generations.items()):
            for relative, path in _files(folder):
                writer.add(f"generations/{node}/{relative}", _bytes(path))
        qa = Path(str(config["qa"])) if "qa" in config else None
        if qa is not None and qa.is_dir():
            for relative, path in _files(qa):
                writer.add(f"qa/{relative}", _bytes(path))
        writer.add("DATA-DICTIONARY.md", _tables(writer, generations).encode())
        writer.add("README.md", _readme(cutoff, manifest["release_id"]).encode())
        code = {
            "code_commit": config["code_commit"],
            "repository": "git@github.com:dachent/quant_engine.git",
            "release_id": manifest["release_id"],
        }
        writer.add("code.json", canonical_json_bytes(code))
        withheld += writer.withheld
        listing = {
            "schema": SCHEMA,
            "cutoff": cutoff,
            "release_id": manifest["release_id"],
            "report_sha256": report_sha,
            "members": writer.members,
            "withheld": withheld,
            "named_sha256_without_a_governed_copy": unresolved,
        }
        packed.writestr("MANIFEST.json", canonical_json_bytes(listing))
        packed.writestr(
            "SHA256SUMS.txt",
            "".join(
                f"{m['sha256']}  {m['path']}\n"
                for m in writer.members
                if "stored_as" not in m
            ),
        )
    proof = verify(built, panel=panel)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / name
    shutil.copyfile(archive._long(built), archive._long(target))
    sha = archive._sha(built)
    if archive._sha(target) != sha:
        raise ExportError(f"{target} differs from what was built")
    shutil.rmtree(archive._long(staging))
    return {
        "schema": SCHEMA,
        "status": "VERIFIED",
        "export": target.as_posix(),
        "sha256": sha,
        "bytes": target.stat().st_size,
        "files": len(writer.members),
        "withheld": len(withheld),
        "panel": proof,
    }


def verify(export: Path, *, panel: Path | None = None) -> dict[str, Any]:
    """Every member matches its sha256, and nothing the panel carries or drops is missing.

    ``panel`` is a panel generation folder, of this release or of the old self-contained form.
    """

    with zipfile.ZipFile(archive._long(export)) as packed:
        listing = json.loads(packed.read("MANIFEST.json"))
        by_path = {m["path"]: m for m in listing["members"]}
        for member in listing["members"]:
            if "stored_as" not in member:
                digest = hashlib.sha256(packed.read(member["path"])).hexdigest()
                if digest != member["sha256"]:
                    raise ExportError(f"{member['path']} does not match its sha256")

        def require(name: str, content: bytes) -> None:
            member = by_path.get(name)
            if (
                member is None
                or member["sha256"] != hashlib.sha256(content).hexdigest()
            ):
                raise ExportError(
                    f"the export does not hold {name} as the panel has it"
                )

        out: dict[str, Any] = {"members_checked": len(by_path)}
        if panel is None:
            return out
        data = _bytes(panel / "data" / "dashboard_data.json")
        require("generations/portfolio-panel/data/dashboard_data.json", data)
        parsed = json.loads(data)
        report_name = f"generations/portfolio-report/{_REPORT}"
        if (
            by_path.get(report_name, {}).get("sha256")
            != parsed["meta"]["report_sha256"]
        ):
            raise ExportError(
                "the export's report is not the one the panel was built from"
            )

        script = _bytes(panel / "data" / "dashboard_data.js")
        descriptor = json.loads(script[script.index(b"{") : script.rindex(b"}") + 1])
        parts = [
            gzip.decompress(base64.b64decode(p["gzip_base64"], validate=True))
            for p in descriptor["parts"]
        ]
        dropped = descriptor.get("display_drop", {}).get("keys", [])
        expected = canonical_json_bytes(drop_keys(parsed, dropped)) if dropped else data
        if b"".join(parts) != expected:
            raise ExportError(
                "the page's data is not the exported data less its declared fields"
            )
        out["dropped_field_names"] = len(dropped)

        page = _bytes(panel / "index.html")
        if b"data-download-payload-prefix" in page:
            from portfolio_control_panel import REPORT_DOWNLOAD, embedded_download_bytes

            require(
                report_name, embedded_download_bytes(page.decode(), REPORT_DOWNLOAD)
            )
            out["embedded_report_held"] = True
    return out


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("create", help="write the export of the newest archived release")
    c.add_argument("--config", type=Path, required=True)
    c.add_argument("--spec", type=Path, required=True, help="the production spec")
    c.add_argument("--archive-root", type=Path, required=True)
    c.add_argument("--out-dir", type=Path)
    c.add_argument("--out", type=Path, help="write the receipt here")
    v = sub.add_parser("verify", help="prove an export complete")
    v.add_argument("export", type=Path)
    v.add_argument("--panel", type=Path, help="a panel generation folder to cover")
    a = parser.parse_args(argv)
    try:
        if a.command == "create":
            out = create(a.config, a.spec, a.archive_root, out_dir=a.out_dir)
            if a.out:
                archive._write_atomic(a.out, out)
        else:
            out = verify(a.export, panel=a.panel)
    except (ExportError, archive.ArchiveError, OSError, KeyError) as error:
        print(f"refused: {error}", file=sys.stderr)
        return 1
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
