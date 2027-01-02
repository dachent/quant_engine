from __future__ import annotations

import base64
import csv
import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import zipfile

import pyarrow.parquet as pq
import pytest

from quant_engine.core.contracts import canonical_json_bytes

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import release_archive  # noqa: E402
import release_export  # noqa: E402
import release_export_tables  # noqa: E402

LOGIN = b'{"authorization": "Bearer abcdefghijklmnop"}'


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _write(path: Path, content: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _release(tmp_path: Path) -> dict[str, Path]:
    """A minimal archived release: one input, one capture, a report and a panel."""

    workspace = tmp_path / "data"
    capture = b"date,close\n2026-01-02,1\n"
    sha = _sha(capture)
    _write(
        workspace / "dataX/source-runs/r1/artifacts/objects" / sha[:2] / sha, capture
    )
    report = canonical_json_bytes({"rows": [{"date": "2026-01-02", "value": "0.5"}]})
    data = {
        "meta": {"report_sha256": _sha(report), "portfolio_as_of": "2026-01-02"},
        "leverage_disclosures": [{"amount": "1", "source_hash": "abc"}],
    }
    full = canonical_json_bytes(data)
    shown = canonical_json_bytes({**data, "leverage_disclosures": [{"amount": "1"}]})
    descriptor = {
        "display_drop": {"keys": ["source_hash"]},
        "parts": [{"gzip_base64": base64.b64encode(gzip.compress(shown)).decode()}],
    }
    generations = {
        "portfolio-report": {"portfolio-report-data.json": report},
        "portfolio-panel": {
            "index.html": b"<html></html>",
            "data/dashboard_data.json": full,
            "data/dashboard_data.js": b"window.PORTFOLIO_DATA_PARTS = "
            + json.dumps(descriptor).encode()
            + b";\n",
        },
        "provider-x": {"x.json": json.dumps({"artifact_sha256": sha}).encode()},
    }
    nodes = []
    for root, files in generations.items():
        folder = tmp_path / "out" / root
        for name, content in files.items():
            _write(folder / name, content)
        nodes.append(
            {
                "node_id": f"publish-{root}",
                "root_id": root,
                "generation_id": "g",
                "source_dir": str(folder),
            }
        )
    archives = tmp_path / "archives"
    archive = archives / "2026-01-02-r"
    held = b"provider download"
    shard = release_archive._shard_name("inputs", _sha(held))
    (archive).mkdir(parents=True)
    with zipfile.ZipFile(archive / shard, "w") as packed:
        packed.writestr(_sha(held), held)
    manifest = canonical_json_bytes(
        {
            "cutoff": "2026-01-02",
            "release_id": "r" * 64,
            "inputs": [
                {"path": "ev/download.txt", "sha256": _sha(held), "size": len(held)},
                {"path": "ev/har.json", "sha256": "0" * 64, "withheld": "login data"},
            ],
        }
    )
    _write(archive / "manifest.json", manifest)
    _write(
        archives / "LATEST.json",
        canonical_json_bytes(
            {
                "schema": release_archive.LATEST_SCHEMA,
                "archive": archive.name,
                "manifest_sha256": _sha(manifest),
            }
        ),
    )
    config = _write(
        tmp_path / "run.json",
        canonical_json_bytes(
            {
                "requested_as_of": "2026-01-02",
                "source_workspace": str(workspace),
                "cycle": str(tmp_path / "cycle"),
                "code_commit": "c" * 40,
                "authority_roots": {"portfolio-panel": str(workspace / "panel")},
            }
        ),
    )
    spec = _write(tmp_path / "spec.json", canonical_json_bytes({"nodes": nodes}))
    return {
        "config": config,
        "spec": spec,
        "archives": archives,
        "panel": tmp_path / "out" / "portfolio-panel",
        "workspace": workspace,
    }


def test_export_holds_inputs_outputs_tables_and_no_login_data(tmp_path: Path) -> None:
    release = _release(tmp_path)
    _write(release["panel"] / "qa" / "session.json", LOGIN)
    receipt = release_export.create(
        release["config"], release["spec"], release["archives"]
    )
    export = Path(receipt["export"])
    assert export.parent == release["workspace"] / "exports"
    assert receipt["status"] == "VERIFIED"
    assert receipt["panel"]["dropped_field_names"] == 1
    assert receipt["withheld"] == 2
    with zipfile.ZipFile(export) as packed:
        names = set(packed.namelist())
        assert "inputs/ev/download.txt" in names
        assert any(name.startswith("governed/dataX/") for name in names)
        assert "generations/portfolio-panel/data/dashboard_data.json" in names
        assert "generations/portfolio-panel/qa/session.json" not in names
        assert all(b"abcdefghijklmnop" not in packed.read(name) for name in names)
        rows = list(
            csv.DictReader(
                io.StringIO(packed.read("tables/portfolio-report/rows.csv").decode())
            )
        )
        assert rows == [{"date": "2026-01-02", "value": "0.5"}]
        assert b"tables/portfolio-report/rows" in packed.read("DATA-DICTIONARY.md")
        assert json.loads(packed.read("code.json"))["code_commit"] == "c" * 40


def test_verify_refuses_a_panel_value_the_export_does_not_hold(tmp_path: Path) -> None:
    release = _release(tmp_path)
    receipt = release_export.create(
        release["config"], release["spec"], release["archives"]
    )
    data = release["panel"] / "data" / "dashboard_data.json"
    data.write_bytes(data.read_bytes().replace(b'"abc"', b'"abd"'))
    with pytest.raises(release_export.ExportError, match="does not hold"):
        release_export.verify(Path(receipt["export"]), panel=release["panel"])


def test_tables_keep_every_record_and_its_data_keys() -> None:
    tables = release_export_tables.tables_of(
        {
            "modes": {
                "LIVE_ONLY": [
                    {
                        "series_id": "a",
                        "fit": {"alpha": "0.1"},
                        "per_date": [{"date": "2026-01-02", "betas": {"MKT_RF": "1"}}],
                    }
                ]
            },
            "values": {"2026-01-02": "0.25"},
            "pairs": [["2026-01-02", 3]],
        }
    )
    assert tables["modes"]["columns"] == {
        "key1": ["LIVE_ONLY"],
        "series_id": ["a"],
        "fit.alpha": ["0.1"],
    }
    assert tables["modes.per_date"]["columns"] == {
        "key1": ["LIVE_ONLY"],
        "series_id": ["a"],
        "date": ["2026-01-02"],
        "betas.MKT_RF": ["1"],
    }
    assert tables["values"]["columns"]["value"] == ["0.25"]
    assert tables["pairs"]["columns"] == {"c0": ["2026-01-02"], "c1": [3]}
    parquet, _text, columns = release_export_tables.encode(tables["modes.per_date"])
    assert pq.read_table(io.BytesIO(parquet)).num_rows == 1
    assert ("betas.MKT_RF", "double") in columns
