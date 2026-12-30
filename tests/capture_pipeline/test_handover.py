"""A history that another series takes over from need only reach that series' first date."""

from __future__ import annotations

import json
from pathlib import Path

from tools import capture_pipeline as cp

REPO = Path(__file__).parents[2]


def _gaps(tmp_path: Path, twin_end: str, live: tuple[str, str] | None) -> set[str]:
    run = tmp_path / "p123_model_live" / "r1"
    run.mkdir(parents=True, exist_ok=True)
    files = {"strategy_1853549_perf.csv": f"Date\n2020-05-12\n{twin_end}\n"}
    if live:
        files["strategy_1853536_perf.csv"] = f"Date\n{live[0]}\n{live[1]}\n"
    for name, text in files.items():
        (run / name).write_text(text, encoding="utf-8")
    cp.hash_files(
        run,
        run / cp.MANIFEST_NAME,
        source_id="p123_model_live",
        captured_on="2026-12-29",
        tool="t",
    )
    source = cp.load_sources(
        REPO / "contracts/capture-sources-v1.json", repo_root=REPO
    )["p123_model_live"]
    return {
        item.item_id
        for item, reason, _ in cp.item_gaps(
            source, pins={}, evidence_root=tmp_path, cutoff="2026-12-24"
        )
        if reason == "ITEM_STALE"
    }


def test_the_twin_needs_the_handover_date_and_the_live_book_the_cutoff(
    tmp_path: Path,
) -> None:
    assert _gaps(tmp_path / "a", "2026-12-21", ("2025-05-09", "2026-12-25")) == set()
    assert "p123_1853549_returns" in _gaps(
        tmp_path / "b", "2025-05-01", ("2025-05-09", "2026-12-25")
    )
    assert "p123_1853536_returns" in _gaps(
        tmp_path / "c", "2026-12-21", ("2025-05-09", "2026-12-21")
    )
    assert "p123_1853549_returns" in _gaps(tmp_path / "d", "2026-12-21", None)


def test_the_contract_hands_over_only_the_backtest_twin() -> None:
    doc = json.loads(
        (REPO / "contracts/capture-sources-v1.json").read_text(encoding="utf-8")
    )
    handed = {
        i["id"]
        for s in doc["sources"]
        for i in s["items"]
        if "hands_over_to" in i["end"]
    }
    assert handed == {
        f"p123_1853549_{k}" for k in ("returns", "trades", "holdings", "dated_holdings")
    }
