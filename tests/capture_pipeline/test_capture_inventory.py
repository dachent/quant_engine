"""A capture short of what the last release had is refused, and the login is kept."""

from __future__ import annotations

import json
from pathlib import Path

from tools import capture_inventory as ci
from tools import capture_refresh as cr


def _write(root: Path, name: str, rows: int = 0) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / name).write_text("h\n" + "r\n" * rows, encoding="utf-8")


def test_missing_shrunk_and_fewer_hashed_files_are_reported(tmp_path: Path) -> None:
    last, new = tmp_path / "last", tmp_path / "new"
    for name, rows in (
        ("a_pricehistory.csv", 5),
        ("b.csv", 1),
        ("run-20261218.json", 0),
    ):
        _write(last, name, rows)
    _write(last, "0" * 64 + ".bin")
    _write(last, "1" * 64 + ".bin")
    _write(new, "a_pricehistory.csv", 4)
    _write(new, "run-20261224.json")
    _write(new, "2" * 64 + ".bin")
    assert ci.shortfalls(ci.inventory(last), last) == []
    assert ci.shortfalls(ci.inventory(last), new) == [
        ("<counted>.bin", "FEWER_FILES 2->1"),
        ("a_pricehistory.csv", "ROWS_SHRANK 5->4"),
        ("b.csv", "NOT_CAPTURED"),
    ]


def test_a_shorter_capture_than_last_release_warns_and_releases(
    tmp_path, monkeypatch, capsys
) -> None:
    inventory = tmp_path / "inventory.json"
    inventory.write_text(
        json.dumps({"composer_balance": {"never.csv": 0}}), encoding="utf-8"
    )
    monkeypatch.setattr(cr, "INVENTORY", inventory)
    monkeypatch.setattr(cr, "item_gaps", lambda *a, **k: [])
    sources = cr.load_sources(
        Path(__file__).parents[2] / "contracts/capture-sources-v1.json",
        repo_root=Path(__file__).parents[2],
    )
    assert (
        cr.release_login(sources["composer_balance"], sources, tmp_path, "2026-12-24")
        == 0
    )
    assert (
        "WARNING composer_balance  never.csv  NOT_CAPTURED" in capsys.readouterr().out
    )


def test_page_numbers_match_with_or_without_padding() -> None:
    assert ci.key("r2g_1_page_0001.json") == ci.key("r2g_1_page_1.json")
    assert ci.key("r2g_1_page_10.json") != ci.key("r2g_1_page_1.json")
