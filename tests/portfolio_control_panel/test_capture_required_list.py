"""The required list comes from what a release read, is written by the driver and gates the next refresh."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import zipfile

import pytest

from tools import capture_pipeline as pipeline
from tools import capture_refresh
from tools import p123_settings_check as settings_check

REPO = Path(__file__).resolve().parents[2]
required = capture_refresh.capture_required_list

SETTINGS = "out/har-root/csv/strategy_1_trading_system_settings.csv"
HISTORY = "out/zero-financing/schwab-history-page-abc.txt"


def _archive(root: Path) -> Path:
    bodies = {
        "out/run.json": json.dumps({"spec": "C:/Dev/scratch/out/ledger-spec.json"}),
        "out/ledger-spec.json": json.dumps(
            {
                "captures": "C:/Dev/scratch/out/zero-financing/SHA256SUMS.txt",
                "version": "C:/Dev/scratch/" + SETTINGS,
            }
        ),
        SETTINGS: "setting,value\nUniverse,A\n",
        HISTORY: "history page\n",
    }
    sha = {k: hashlib.sha256(v.encode()).hexdigest() for k, v in bodies.items()}
    bodies["out/zero-financing/SHA256SUMS.txt"] = f"{sha[HISTORY]} *x\n"
    sha["out/zero-financing/SHA256SUMS.txt"] = hashlib.sha256(
        bodies["out/zero-financing/SHA256SUMS.txt"].encode()
    ).hexdigest()
    archive = root / "a1"
    archive.mkdir(parents=True)
    with zipfile.ZipFile(archive / "inputs-0.zip", "w") as z:
        for path, body in bodies.items():
            z.writestr(sha[path], body)
    manifest = {
        "run_config": "out/run.json",
        "release_id": "r" * 64,
        "cutoff": "2026-01-02",
        "inputs": [{"path": p, "sha256": sha[p]} for p in bodies],
    }
    (archive / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return archive


def test_the_list_follows_references_to_pages_without_an_item(tmp_path: Path) -> None:
    read = required.read_set(required.Archive(_archive(tmp_path)))
    missing = {e["pattern"] for e in required.report(read, {"sources": []})}
    assert {
        "strategy_*_trading_system_settings.csv",
        "schwab-history-page-abc.txt",
    } <= missing


def test_only_downloads_stop_a_refresh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = {"sources": [{"source_id": "s", "produces": ["*.csv"], "items": []}]}
    read = {"ev/s/r1/a.csv": "", "ev/s/r1/b.har": "", "world/ws/app.js": ""}
    entries = required.report(read, contract)
    assert {e["pattern"]: (e["captured"], e["source"]) for e in entries} == {
        "a.csv": (True, "s:run"),
        "b.har": (True, None),
        "app.js": (False, None),
    }
    built = [e for e in entries if not e["captured"]]
    _published(tmp_path, "r1", built)
    monkeypatch.setattr(required.release_archive, "latest", lambda root: root / "a1")
    required.check(tmp_path)
    assert "WARNING 1 file patterns" in capsys.readouterr().err


def _published(root: Path, release_id: str, entries: list | None) -> None:
    pointer = root / "dataPortfolio" / "releases-refresh-2026"
    pointer.mkdir(parents=True)
    (pointer / "CURRENT_RELEASE.json").write_text(
        json.dumps({"release_id": release_id}), encoding="utf-8"
    )
    archives = root / "evidence" / "release-archives"
    (archives / "a1").mkdir(parents=True)
    if entries is None:
        return
    (archives / "a1" / required.REQUIRED).write_text(
        json.dumps({"release_id": "r1", "entries": entries}), encoding="utf-8"
    )
    (archives / "a1" / required.INVENTORY).write_text("{}", encoding="utf-8")


ORPHAN = {"provider": "schwab", "pattern": "p", "count": 1, "source": None}


@pytest.mark.parametrize(
    ("release_id", "entries", "why"),
    [
        ("r1", None, "no required list"),
        ("r2", [], "older than the last published release"),
        ("r1", [ORPHAN], "no capture source"),
    ],
)
def test_refresh_refuses_before_any_login(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    release_id: str,
    entries: list | None,
    why: str,
) -> None:
    _published(tmp_path, release_id, entries)
    monkeypatch.setattr(required.release_archive, "latest", lambda root: root / "a1")
    called: list[str] = []
    monkeypatch.setattr(
        capture_refresh, "refresh_table", lambda *a, **k: called.append("login")
    )
    argv = ["--data-root", str(tmp_path), "--cutoff", "2026-01-02"]
    argv += ["--pins", str(tmp_path / "pins"), "--evidence-root", str(tmp_path)]
    assert capture_refresh.main(argv) == 2
    assert why in capsys.readouterr().err
    assert not called


def test_the_driver_records_the_list_and_nothing_verifies_without_it() -> None:
    stages = json.loads((REPO / "ops/mvp2-release/release-stages.json").read_bytes())[
        "stages"
    ]
    by_id = {s["id"]: s for s in stages}
    assert "{tools}/capture_required_list.py" in by_id["release-record"]["argv"]
    assert by_id["release-record"]["requires"] == ["archive"]
    assert "release-record" in by_id["pack-evidence"]["requires"]


@pytest.mark.skipif(
    not os.environ.get("QE_RELEASE_ARCHIVES"), reason="needs the real release archives"
)
def test_replay_flags_the_pages_missed_in_c7ac6f09() -> None:
    contract = json.loads(required.CONTRACT.read_bytes())
    for source in contract["sources"]:  # the contract as it was before this finding
        source["items"] = [
            i for i in source.get("items", ()) if i["id"] != "schwab_margin_history"
        ]
    archive = Path(os.environ["QE_RELEASE_ARCHIVES"]) / "2026-12-18-c7ac6f09d80a"
    entries = required.report(required.read_set(required.Archive(archive)), contract)
    orphans = [e["pattern"] for e in entries if not e["source"]]
    assert "strategy_*_trading_system_settings.csv" in orphans
    assert any(p.startswith("schwab-history") for p in orphans)
    fund = [e for e in entries if e["pattern"].startswith("fund_") and e["captured"]]
    assert fund and all(e["source"] for e in fund)  # one Quantbase run writes them


def test_every_file_the_12_24_capture_folders_held_has_a_source() -> None:
    read = dict.fromkeys(
        [
            "ev/grizzlybulls_signals/menu-check/live.csv",
            "ev/grizzlybulls_signals/menu-check/blended.csv",
            "ev/p123_model_live/r1/books/capture/raw/p123_investment_resource.json",
            "ev/vtma_volatis_robuxio_models/r1/RUNBOOK_QUANTBASE.md",
            "ev/yahoo_market_data/r3/pull/base/config.json",
            "ev/yahoo_market_data/r3/pull/base/stage/base/MANIFEST.json",
            "ev/yahoo_market_data/r3/pull/base/stage/base/coverage.json",
            "ev/yahoo_market_data/r3/pull/base/stage/base/raw/base-proxies/history.csv",
        ],
        "",
    )
    entries = required.report(read, json.loads(required.CONTRACT.read_bytes()))
    assert not required._orphans(entries)


def test_the_record_stage_names_an_unsourced_download_at_once(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "ev").mkdir()
    (tmp_path / "run.json").write_text(
        json.dumps({"capture_evidence_root": str(tmp_path / "ev")}), encoding="utf-8"
    )
    monkeypatch.setattr(required.release_archive, "latest", lambda root: tmp_path)
    monkeypatch.setattr(
        required, "derive", lambda root: {"entries": [{**ORPHAN, "captured": True}]}
    )
    required.record(tmp_path / "run.json", tmp_path)
    assert "no capture source: schwab  p  (1)" in capsys.readouterr().err


def test_a_newer_download_that_ends_earlier_is_warned(tmp_path: Path) -> None:
    for run, day, last in (
        ("kept", "2026-12-23", "12/17"),
        ("r1", "2026-12-28", "04/08"),
    ):
        folder = tmp_path / "s" / run
        folder.mkdir(parents=True)
        (folder / "t.csv").write_text(f"Date\n2026-{last.replace('/', '-')}\n")
        (folder / pipeline.MANIFEST_NAME).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "source_id": "s",
                    "captured_on": day,
                    "files": {"t.csv": {}},
                }
            )
        )
    item = pipeline.Item(
        "i", "trades", "t.csv", None, "LAST_DATE", "Date", 0, None, None, None, None
    )
    source = type("S", (), {"source_id": "s", "items": (item,)})()
    [(_, why, end)] = pipeline.newer_ends_earlier(
        source, pins={}, evidence_root=tmp_path
    )
    assert (why, end) == ("NEWER_DOWNLOAD_ENDS_EARLIER", "2026-04-08")


def test_settings_differences_are_warnings(tmp_path: Path) -> None:
    name = "strategy_1_trading_system_settings.csv"
    for folder, value in (("old", "A"), ("new", "B")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).write_text(f"setting,value\nUniverse,{value}\n")
    assert settings_check.compare(tmp_path / "old", tmp_path / "new") == [
        "1: Universe: 'A' -> 'B'"
    ]


def test_every_read_file_gets_a_producer_and_only_unknown_ones_are_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = required.Archive(_archive(tmp_path))
    read = required.read_set(archive)
    files = required.producers(archive, read, [])
    assert {f["path"] for f in files} == set(read)
    assert "out/run.json" in required._unknown(files)
    earlier = {
        "release_id": "p" * 64,
        "inputs": [{"path": "world/in/pred-spec-1.json", "sha256": files[0]["sha256"]}],
    }
    [carried] = [
        f["producer"]
        for f in required.producers(archive, read, [earlier])
        if f["producer"]["kind"] == "carried"
    ]
    assert carried["release_id"] == "p" * 64
    assert carried["producer"]["tool"] == "tools/release_prepare_cycle.py"


def test_producers_are_download_stage_or_command() -> None:
    rules = [
        json.loads(p.read_bytes())
        for p in (required.CONTRACT, required.STAGES, required.PRODUCERS)
    ]
    kind = lambda path: required.producer([path], *rules)["kind"]  # noqa: E731
    assert kind("world/p1/resolved-cycle.json") == "driver-stage"
    assert kind("world/in/pred-spec-1224.json") == "command"
    assert kind("world/oracle/n2/expected-baseline.json") == "unknown"
    for rule in rules[2]["producers"]:
        if "tool" in rule:
            assert (REPO / rule["tool"]).is_file()
        else:
            assert rule["external"]


def test_identical_copies_count_once(tmp_path: Path) -> None:
    body = "x"
    sha = hashlib.sha256(body.encode()).hexdigest()
    paths = ["out/retry1/a.csv", "out/retry2/a.csv", "out/a.csv"]
    (tmp_path / "manifest.json").write_text(
        json.dumps({"inputs": [{"path": p, "sha256": sha} for p in paths]}),
        encoding="utf-8",
    )
    found = required.references(required.Archive(tmp_path), "out/spec.json", sha)
    assert found == {"out/a.csv"}
