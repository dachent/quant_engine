"""The static archive tool writes a verifiable zip and refuses a panel whose payload no longer matches its hash."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import build_static_archive as tool  # noqa: E402

PANEL, REPORT, LEDGER, BASE = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)


def _put(path: Path, data: bytes | dict) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    path.write_bytes(raw)
    return raw


def _root(tmp_path: Path) -> Path:
    portfolio = tmp_path / "dataPortfolio"
    for family, gid in (
        ("control-panel", PANEL),
        ("provider-ledger", LEDGER),
        ("baseline", BASE),
    ):
        _put(
            portfolio / family / "CURRENT.json",
            {"generation_id": gid, "state": "PUBLISHED"},
        )
    panel = portfolio / "control-panel" / "generations" / PANEL
    hashes = {}
    for name in (
        "index.html",
        "app.js",
        "styles.css",
        "analytics.css",
        "data/dashboard_data.js",
        "data/dashboard_data.json",
        "data/freshness-health.json",
    ):
        hashes[name] = hashlib.sha256(
            _put(panel / name, b"payload " + name.encode())
        ).hexdigest()
    report = portfolio / "reporting" / "generations" / REPORT
    report_sha = hashlib.sha256(
        _put(report / "portfolio-report-data.json", b"{}")
    ).hexdigest()
    _put(
        panel / "candidate.json",
        {
            "artifact_sha256": hashes,
            "report_generation_id": REPORT,
            "panel_id": "p" * 64,
            "panel_schema_version": 26,
            "portfolio_as_of": "2026-11-20",
            "decomposition_generation_id": "e" * 64,
            "correlation_generation_id": "f" * 64,
            "embedded_artifacts": {
                "downloads/portfolio-report-data.json": {"sha256": report_sha}
            },
        },
    )
    _put(panel / "generation.json", {})
    for name in tool.QA_FILES:
        _put(panel / "qa" / name, {})
    for src, _ in tool.REPORT_FILES:
        _put(report / src, {})
    _put(report / "input" / "x.json", {})
    _put(portfolio / "reporting" / "validation" / REPORT / "findings.json", [])
    ledger = portfolio / "provider-ledger" / "generations" / LEDGER
    for name in tool.LEDGER_FILES:
        _put(ledger / name, {})
    _put(portfolio / "provider-ledger" / "validation" / LEDGER / "findings.json", [])
    _put(
        portfolio / "baseline" / "generations" / BASE / "portfolio-baseline.json",
        {"strategy_version_catalog": {"k": 1}},
    )
    for name in tool.OWNER_VIEW:
        _put(portfolio / "control-panel" / "validation" / PANEL / name, b"{}")
    bundle = tmp_path / tool.DESIGN_BUNDLE
    bundle.parent.mkdir(parents=True)
    with zipfile.ZipFile(bundle, "w") as z:
        z.writestr("files/Strategies/a.pdf", b"doc")
        z.writestr("members/m.xlsx", b"member")
    manifest = tmp_path / tool.DESIGN_MANIFEST_DIR
    _put(manifest / "design-source-manifest.json", {})
    _put(manifest / "design-source-manifest-README.md", b"notes")
    return tmp_path


def _args(root: Path, out: Path, *extra: str) -> list[str]:
    return [
        "build",
        "--data-root",
        str(root),
        "--out-dir",
        str(out),
        "--data-date",
        "2026-11-23",
        *extra,
    ]


def test_build_names_the_zip_and_it_verifies(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert tool.main(_args(root, tmp_path / "out")) == 0
    final = tmp_path / "out" / "qe_cp_aaaaaaaa_20261123_cutoff-20261120.zip"
    assert tool.verify(final) == 0
    names = set(zipfile.ZipFile(final).namelist())
    assert "data/ledger/provider-ledger.json" in names
    assert "strategy-design/files/members/m.xlsx" in names
    assert not list((tmp_path / "out").glob("*.part"))


def test_no_ledger_omits_it(tmp_path: Path) -> None:
    root = _root(tmp_path)
    tool.main(_args(root, tmp_path / "out", "--no-ledger"))
    names = zipfile.ZipFile(next((tmp_path / "out").glob("*.zip"))).namelist()
    assert not [n for n in names if n.startswith("data/ledger/")]


def test_a_payload_that_no_longer_matches_candidate_is_refused(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "dataPortfolio/control-panel/generations" / PANEL / "app.js").write_bytes(
        b"edited"
    )
    with pytest.raises(tool.ArchiveError, match="app.js"):
        tool.main(_args(root, tmp_path / "out"))
    assert not list((tmp_path / "out").glob("*"))


def test_existing_archive_is_not_overwritten(tmp_path: Path) -> None:
    root = _root(tmp_path)
    tool.main(_args(root, tmp_path / "out"))
    with pytest.raises(tool.ArchiveError, match="overwrite"):
        tool.main(_args(root, tmp_path / "out"))
