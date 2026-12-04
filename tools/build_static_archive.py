"""Static review archive: one self-contained zip of the current control panel, its data and its raw ledger.

Manual trigger only.  This is not a stage of the refresh or of the release driver: it reads published generations,
writes one zip, and changes nothing the release binds (see ``docs/static-archive-runbook.md``).

    python tools/build_static_archive.py build --data-root DIR --out-dir DIR --data-date YYYY-MM-DD \\
        [--panel-generation ID] [--design-bundle ZIP] [--design-manifest-dir DIR] [--notes-file MD] \\
        [--release-id ID] [--code-commit SHA] [--code-tree SHA] [--no-ledger]
    python tools/build_static_archive.py verify --zip ZIP

``build`` takes the panel generation from ``control-panel/CURRENT.json`` (or ``--panel-generation``), refuses to write
unless every panel payload matches the hash its own ``candidate.json`` records, streams each entry from its source
(no staging copy), writes ``SHA256SUMS.txt`` last, then reads the finished zip back and checks every entry.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any
import zipfile

CHUNK = 1 << 20
ID64 = re.compile(r"^[0-9a-f]{64}$")
REPORT_FILES = (
    ("generation.json", "manifests/report/generation.json"),
    ("report-verification.json", "manifests/report/report-verification.json"),
    (
        "epoch-independent-verification.json",
        "manifests/report/epoch-independent-verification.json",
    ),
    ("epoch-manifest-source.json", "manifests/report/epoch-manifest-source.json"),
    (
        "account-strategy-manifest.json",
        "manifests/report/account-strategy-manifest.json",
    ),
)
LEDGER_FILES = (
    "provider-ledger.json",
    "admit-or-declare-receipt.json",
    "generation.json",
)
OWNER_VIEW = ("owner-view.md", "owner-view.json", "owner-view.js", "findings.json")
QA_FILES = (
    "qa-validation.json",
    "semantic-validation.json",
    "interaction-results.json",
)
PANEL_PAYLOAD = (
    "index.html",
    "app.js",
    "styles.css",
    "analytics.css",
    "data/dashboard_data.js",
)
DESIGN_BUNDLE = "evidence/releases/2026-10-19-r1/design-intake-admitted-sources.zip"
DESIGN_MANIFEST_DIR = "audit/coding/2026-10-16_claude_475-design-intake"


class ArchiveError(RuntimeError):
    """A source is missing or does not match the hash that binds it."""


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


def _json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def _current_id(root: Path, family: str) -> str:
    pointer = _json(root / family / "CURRENT.json")
    generation_id = pointer["generation_id"]
    if pointer.get("state") != "PUBLISHED" or not ID64.match(generation_id):
        raise ArchiveError(
            f"{family}/CURRENT.json is not a published generation: {pointer}"
        )
    return str(generation_id)


def _require(path: Path) -> Path:
    if not path.is_file():
        raise ArchiveError(f"missing source: {path}")
    return path


def _check_hash(path: Path, expected: str, label: str) -> None:
    actual = _sha256_file(path)
    if actual != expected:
        raise ArchiveError(f"{label}: sha256 {actual} != recorded {expected}")


def _plan(
    args: argparse.Namespace,
) -> tuple[list[tuple[str, Path | bytes]], dict[str, Any]]:
    """(entry name, source file or bytes) in write order, plus the facts the README quotes."""
    root = Path(args.data_root)
    portfolio = root / "dataPortfolio"
    panel_id = args.panel_generation or _current_id(portfolio, "control-panel")
    panel = portfolio / "control-panel" / "generations" / panel_id
    candidate = _json(_require(panel / "candidate.json"))
    report_id = candidate["report_generation_id"]
    ledger_id = _current_id(portfolio, "provider-ledger")
    baseline_id = _current_id(portfolio, "baseline")
    report = portfolio / "reporting" / "generations" / report_id
    ledger = portfolio / "provider-ledger" / "generations" / ledger_id
    validation = portfolio / "control-panel" / "validation" / panel_id

    hashes = candidate["artifact_sha256"]
    for name, expected in hashes.items():
        _check_hash(_require(panel / name), expected, f"panel {name}")
    embedded = candidate["embedded_artifacts"]["downloads/portfolio-report-data.json"]
    report_data = _require(report / "portfolio-report-data.json")
    _check_hash(report_data, embedded["sha256"], "portfolio-report-data.json")

    plan: list[tuple[str, Path | bytes]] = [
        (f"panel/{n}", _require(panel / n)) for n in PANEL_PAYLOAD
    ]
    plan += [
        ("data/dashboard_data.json", _require(panel / "data" / "dashboard_data.json")),
        (
            "data/freshness-health.json",
            _require(panel / "data" / "freshness-health.json"),
        ),
    ]
    baseline = _json(
        _require(
            portfolio
            / "baseline"
            / "generations"
            / baseline_id
            / "portfolio-baseline.json"
        )
    )
    catalog = json.dumps(baseline["strategy_version_catalog"], indent=1).encode("utf-8")
    plan.append(("data/strategy-version-catalog.json", catalog))
    plan.append(("data/report/portfolio-report-data.json", report_data))
    if not args.no_ledger:
        plan += [(f"data/ledger/{n}", _require(ledger / n)) for n in LEDGER_FILES]
        plan.append(
            (
                "data/ledger/findings.json",
                _require(
                    portfolio
                    / "provider-ledger"
                    / "validation"
                    / ledger_id
                    / "findings.json"
                ),
            )
        )
    plan += [
        ("manifests/candidate.json", panel / "candidate.json"),
        ("manifests/panel-generation.json", _require(panel / "generation.json")),
    ]
    plan += [(dest, _require(report / src)) for src, dest in REPORT_FILES]
    for item in sorted((report / "input").iterdir()):
        plan.append((f"manifests/report/input/{item.name}", item))
    plan.append(
        (
            "manifests/report/findings.json",
            _require(
                portfolio / "reporting" / "validation" / report_id / "findings.json"
            ),
        )
    )
    plan += [(f"qa/{n}", _require(panel / "qa" / n)) for n in QA_FILES]
    plan += [(f"review/{n}", _require(validation / n)) for n in OWNER_VIEW]

    bundle = Path(args.design_bundle) if args.design_bundle else root / DESIGN_BUNDLE
    manifest_dir = (
        Path(args.design_manifest_dir)
        if args.design_manifest_dir
        else root / DESIGN_MANIFEST_DIR
    )
    plan.append(
        (
            "strategy-design/design-source-manifest.json",
            _require(manifest_dir / "design-source-manifest.json"),
        )
    )
    plan.append(
        (
            "strategy-design/design-source-manifest-README.md",
            _require(manifest_dir / "design-source-manifest-README.md"),
        )
    )
    with zipfile.ZipFile(_require(bundle)) as source:
        members = [m.filename for m in source.infolist() if not m.is_dir()]
    # the bundle keeps source documents under files/ and zip-member extracts under members/; both land under files/
    plan += [
        (
            f"strategy-design/{m if m.startswith('files/') else 'files/' + m}",
            ("zip", bundle, m),
        )
        for m in members
    ]  # type: ignore[misc]

    facts = {
        "panel_id": panel_id,
        "panel_content_id": candidate["panel_id"],
        "schema": candidate["panel_schema_version"],
        "cutoff": candidate["portfolio_as_of"],
        "report_id": report_id,
        "decomposition_id": candidate["decomposition_generation_id"],
        "correlation_id": candidate["correlation_generation_id"],
        "ledger_id": ledger_id,
        "baseline_id": baseline_id,
        "bundle": bundle.name,
        "design_files": len(members),
    }
    return plan, facts


def _readme(args: argparse.Namespace, f: dict[str, Any]) -> bytes:
    notes = Path(args.notes_file).read_text(encoding="utf-8") if args.notes_file else ""
    release = [
        f"- **Release id:** `{args.release_id}`" if args.release_id else "",
        f"- **Code:** quant_engine commit `{args.code_commit}`, tree `{args.code_tree}`"
        if args.code_commit
        else "",
    ]
    ledger = (
        ""
        if args.no_ledger
        else (
            "data/ledger/provider-ledger.json    the raw provider ledger (all providers)\n"
            "data/ledger/admit-or-declare-receipt.json, generation.json, findings.json\n"
        )
    )
    text = f"""# V Capital control panel, generation {f["panel_id"][:8]}, cutoff {f["cutoff"]}

Self-contained snapshot of a quant_engine control panel for review, with the data behind it{"" if args.no_ledger else " and the raw provider ledger"}. Static files only. Every file's sha256 is in `SHA256SUMS.txt`; check the zip with that first (a few files are 50 to 350 MB).

- **Panel generation id:** `{f["panel_id"]}`; panel id `{f["panel_content_id"]}`; schema {f["schema"]}
- **Cutoff (portfolio as-of):** {f["cutoff"]}. Everything is evaluated at that cutoff, not live. Data generated {args.data_date}.
{chr(10).join(x for x in release if x)}
- **Source generations:** report `{f["report_id"]}`, decomposition `{f["decomposition_id"]}`, correlation `{f["correlation_id"]}`, provider ledger `{f["ledger_id"]}`, baseline `{f["baseline_id"]}`

## Layout

Plain JSON (use these to review the numbers):
```
data/dashboard_data.json            the full dashboard payload the panel renders
data/report/portfolio-report-data.json   the complete report (the panel embeds it as gzip)
data/freshness-health.json          freshness assessment per provider and fact at the cutoff
data/strategy-version-catalog.json  per strategy: design / configuration / backtest / benchmark status, hashes, dispositions, gaps
{ledger}```
Verification and audit outputs:
```
manifests/candidate.json            panel candidate manifest: sha256 of every panel artifact, source generation ids
manifests/panel-generation.json     panel builder manifest (QA evidence and bound inputs by hash)
manifests/report/                   report generation, verifications, account-strategy manifest, input/ declarations, findings.json
qa/                                 qa-validation, semantic-validation, interaction-results
review/owner-view.md|json|js        validator output: every finding, grouped, with a fix or owner
review/findings.json                raw panel validator findings
```
Strategy design documents:
```
strategy-design/design-source-manifest.json  hashed design-intake artifacts and the strategy/slot each belongs to
strategy-design/design-source-manifest-README.md  gaps and notes on that intake
strategy-design/files/              {f["design_files"]} admitted source documents from `{f["bundle"]}` (vendor files, trackers, exports, captures)
```
These are mostly vendor disclosures, not full strategy rules; where a source states no rule the catalog says UNAVAILABLE. The bundle is the design-intake bundle named above, not re-captured for this panel unless the catalog cites newer captures.

Runnable panel (the same data compressed, for looking at the UI):
```
panel/index.html  panel/app.js  panel/styles.css  panel/analytics.css  panel/data/dashboard_data.js
```
`panel/index.html` embeds the report as gzip+base64 and `dashboard_data.js` holds the dashboard data as gzip+base64 parts; the plain JSON above is the same content.

Left out on purpose: QA screenshots and PDF (listed by hash in `manifests/panel-generation.json`), per-lens decomposition inputs (build inputs, referenced by hash), per-provider raw captures behind the ledger.

## How to open the panel

Open `panel/index.html` in Chrome or Edge (QA'd as a direct file). If `file://` is blocked, serve `panel/` with any static server (`python -m http.server`). It loads about 100 MB: wait for the top bar to show the cutoff date. The URL hash selects a view (`#command`, `#risk`, `#data`). The top-bar link "Open current" is dead outside the original install.

## How to read it

Immutable accepted snapshot, not live. Labelled gaps ("unavailable", "not derivable") are usually declared gaps, not rendering bugs. Account and strategy ids are pseudonymous internal ids. The validator's own account of known defects and false positives for this panel is `review/owner-view.md`.

## Handling

Real portfolio data{"" if args.no_ledger else " and the raw provider ledger"}. Do not post it publicly or commit it to the public repository. Rendered panel and raw ledgers have different handling rulings for the QC model families, and content from the Portfolio123 web route is private-panel only: check the owner rulings before sending any part of this to a model.
"""
    return (text + ("\n" + notes if notes else "")).encode("utf-8")


def _open_source(source: Path | bytes | tuple[str, Path, str]) -> Iterator[bytes]:
    if isinstance(source, bytes):
        yield source
    elif isinstance(source, tuple):
        with zipfile.ZipFile(source[1]) as z, z.open(source[2]) as handle:
            yield from iter(lambda: handle.read(CHUNK), b"")
    else:
        with source.open("rb") as handle:
            yield from iter(lambda: handle.read(CHUNK), b"")


def verify(path: Path) -> int:
    """Read the zip back: every entry against SHA256SUMS.txt, no extra and no missing entries."""
    with zipfile.ZipFile(path) as z:
        sums = z.read("SHA256SUMS.txt").decode("utf-8").splitlines()
        want = {line.split("  ", 1)[1]: line.split("  ", 1)[0] for line in sums if line}
        names = {i.filename for i in z.infolist() if not i.is_dir()} - {
            "SHA256SUMS.txt"
        }
        if names != set(want):
            raise ArchiveError(
                f"entries differ from SHA256SUMS: {sorted(names ^ set(want))[:5]}"
            )
        for name, expected in want.items():
            digest = hashlib.sha256()
            with z.open(name) as handle:
                for block in iter(lambda: handle.read(CHUNK), b""):
                    digest.update(block)
            if digest.hexdigest() != expected:
                raise ArchiveError(f"read-back mismatch: {name}")
    print(f"verified {len(want)} entries: {path}")
    return 0


def build(args: argparse.Namespace) -> int:
    plan, facts = _plan(args)
    name = f"qe_cp_{facts['panel_id'][:8]}_{args.data_date.replace('-', '')}_cutoff-{facts['cutoff'].replace('-', '')}.zip"
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    final, part = out_dir / name, out_dir / (name + ".part")
    if final.exists():
        raise ArchiveError(f"refusing to overwrite {final}")
    sums: list[str] = []
    with zipfile.ZipFile(part, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for entry, source in [("README.md", _readme(args, facts)), *plan]:
            digest = hashlib.sha256()
            with z.open(entry, "w", force_zip64=True) as sink:
                for block in _open_source(source):
                    digest.update(block)
                    sink.write(block)
            sums.append(f"{digest.hexdigest()}  {entry}")
        z.writestr("SHA256SUMS.txt", "\n".join(sums) + "\n")
    try:
        verify(part)
    except ArchiveError:
        part.unlink()
        raise
    part.rename(final)
    print(f"{final} {final.stat().st_size} bytes sha256 {_sha256_file(final)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="write the archive zip")
    b.add_argument("--data-root", required=True)
    b.add_argument("--out-dir", required=True)
    b.add_argument(
        "--data-date",
        required=True,
        help="YYYY-MM-DD the data was generated (the cycle's evaluated_on)",
    )
    b.add_argument("--panel-generation")
    b.add_argument("--design-bundle")
    b.add_argument("--design-manifest-dir")
    b.add_argument(
        "--notes-file",
        help="owner-reviewed markdown appended to the README (known discrepancies)",
    )
    b.add_argument("--release-id")
    b.add_argument("--code-commit")
    b.add_argument("--code-tree")
    b.add_argument(
        "--no-ledger", action="store_true", help="omit the raw provider ledger"
    )
    v = sub.add_parser(
        "verify", help="read a finished zip back against its SHA256SUMS.txt"
    )
    v.add_argument("--zip", required=True)
    args = parser.parse_args(argv)
    if args.command == "verify":
        return verify(Path(args.zip))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.data_date):
        parser.error("--data-date must be YYYY-MM-DD")
    return build(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ArchiveError as error:
        print(f"refused: {error}", file=sys.stderr)
        sys.exit(2)
