"""The derive-spec builder: chained epochs advance, re-derived windows move their end, shut-down ones are carried."""

from __future__ import annotations

import pytest

import portfolio_model_vs_actual_spec as spec


def _strategy(sid: str, **epoch: object) -> dict:
    return {
        "strategy_id": sid,
        "ops": [
            {"op": "extend_epoch", "input": f"{sid}_port", **epoch},
            {"op": "window_bridge", "drop_windows": [epoch["base_window"]]},
            {"op": "append_notes", "notes": ["last cycle"]},
        ],
    }


def test_build() -> None:
    previous = {
        "recipe": {
            "base_input": "prev_artifact",
            "ledger_input": "provider_ledger",
            "strategies": [
                _strategy(
                    "p123-eu",
                    epoch_path="E10",
                    new_window="E10",
                    base_window="W_full_E",
                    full_window="W_full_F",
                    start="2026-11-23",
                    end="2026-12-18",
                    components={"columns": "E10.components"},
                ),
                _strategy(
                    "volatis-strategy",
                    epoch_path="cutoff",
                    new_window="E6",
                    base_window="ALL",
                    full_window="ALL_cutoff",
                    start="2026-09-18",
                    end="2026-12-18",
                    components={},
                ),
                _strategy(
                    "tt-portfolio",
                    epoch_path="g8",
                    new_window="G8",
                    base_window="ALL",
                    full_window="ALL_cutoff",
                    start="2026-09-03",
                    end="2026-12-04",
                    components={},
                ),
            ],
        }
    }
    recipe, used = spec.build(previous, "2026-12-24", "G")
    eu, volatis, tt = recipe["strategies"]
    assert eu["ops"][0] | {"components": None} == {
        "op": "extend_epoch",
        "input": "p123-eu_port",
        "epoch_path": "E11",
        "new_window": "E11",
        "base_window": "W_full_F",
        "full_window": "W_full_G",
        "start": "2026-12-21",
        "end": "2026-12-24",
        "label": "Epoch 2026-12-21 to cutoff",
        "components": None,
    }
    assert eu["ops"][0]["components"] == {"columns": "E11.components"}
    assert eu["ops"][1]["drop_windows"] == ["W_full_F"]
    assert (volatis["ops"][0]["end"], volatis["ops"][0]["full_window"]) == (
        "2026-12-24",
        "ALL_cutoff",
    )
    assert tt["ops"] == [] and "tt-portfolio_port" not in used
    with pytest.raises(ValueError):
        spec.build(previous, "2026-12-18", "G")
