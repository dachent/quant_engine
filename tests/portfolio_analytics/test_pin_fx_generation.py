from __future__ import annotations

import json
from pathlib import Path

import pytest

from tools import pin_fx_generation as pin


def _generation(root: Path, name: str, rows: list[str], end: str) -> Path:
    path = root / name
    path.mkdir()
    (path / "rates.csv").write_text(
        "date,currency,rate\n" + "\n".join(rows) + "\n", encoding="utf-8"
    )
    (path / "generation.json").write_text(name, encoding="utf-8")
    catalog = {"coverage": {"observed_end": end, "known_gaps": []}}
    (path / "catalog.json").write_text(json.dumps(catalog), encoding="utf-8")
    return path


def test_pin_moves_only_when_history_is_kept_and_reaches_the_cutoff(
    tmp_path: Path,
) -> None:
    old = _generation(tmp_path, "old-id", ["2026-12-18,USDC,1.0"], "2026-12-18")
    good = _generation(
        tmp_path, "new-id", ["2026-12-18,USDC,1.0", "2026-12-24,USDC,1.0"], "2026-12-24"
    )
    revised = _generation(tmp_path, "revised", ["2026-12-18,USDC,1.1"], "2026-12-24")
    assert pin.repin(old, good, "2026-12-24", "pin old-id") == "pin new-id"
    for new, cutoff in ((revised, "2026-12-24"), (good, "2026-12-25")):
        with pytest.raises(SystemExit):
            pin.repin(old, new, cutoff, "pin old-id")
