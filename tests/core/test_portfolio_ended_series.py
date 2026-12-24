"""An ended strategy does not hold back the common date; an active short one does."""

from __future__ import annotations

from datetime import date
import importlib.util
import json
from pathlib import Path

MODULE = Path(__file__).resolve().parents[2] / "tools" / "portfolio_ended_series.py"


def _module(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("ended_series_under_test", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rows = [
        {"strategy_id": name, "effective_end": end, "product_epoch_disposition": kind}
        for name, end, kind in (
            ("ended", "2026-12-06", "INCLUDED_PRODUCT_EPOCH"),
            ("moved", "2026-12-06", "INCLUDED_PRODUCT_EPOCH"),
            ("moved", None, "INCLUDED_PRODUCT_EPOCH"),
            ("active", None, "INCLUDED_PRODUCT_EPOCH"),
        )
    ]
    strategies = [{"strategy_id": "ended", "history_series_id": "Ended series"}]
    for name, payload in (
        ("_CROSSWALK", {"rows": rows}),
        ("_PRODUCT", {"strategies": strategies}),
    ):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        monkeypatch.setattr(module, name, path)
    return module


def test_ended_series_that_reached_its_end_does_not_bound(tmp_path, monkeypatch):
    module = _module(tmp_path, monkeypatch)
    for key in ("ended", "Ended series"):
        dates = {key: {date(2026, 12, 4)}, "active": {date(2026, 12, 18)}}
        assert module.bounding_keys(dates) == ["active"]


def test_short_series_still_bounds_unless_ended_and_complete(tmp_path, monkeypatch):
    module = _module(tmp_path, monkeypatch)
    short = {date(2026, 12, 3)}
    full = {date(2026, 12, 18)}
    for key in ("ended", "moved", "active", "unknown"):
        assert module.bounding_keys({key: short, "other": full}) == [key, "other"]


def test_only_an_ended_series_may_end_before_the_common_end(tmp_path, monkeypatch):
    module = _module(tmp_path, monkeypatch)
    end = "2026-12-18"
    for day, ok in (
        ("2026-12-04", True),
        ("2026-12-06", True),
        ("2026-12-03", False),
        ("2026-12-07", False),
    ):
        assert module.ends_properly("Ended series", day, end) is ok
    assert module.ends_properly("Ended series", "2026-12-01", "2026-12-01")
    for key in ("active", "moved", "unknown"):
        assert module.ends_properly(key, end, end)
        assert not module.ends_properly(key, "2026-12-04", end)


def test_admitted_accounts_include_ended_epochs(tmp_path, monkeypatch):
    module = _module(tmp_path, monkeypatch)
    rows = [
        {"account_id": a, "product_epoch_disposition": kind}
        for a, kind in (("kept", "INCLUDED_PRODUCT_EPOCH"), ("out", "EXCLUDED"))
    ]
    module._CROSSWALK.write_text(json.dumps({"rows": rows}), encoding="utf-8")
    assert module.admitted_account_ids() == {"kept"}


def test_model_vs_actual_measures_an_ended_strategy_to_its_own_end(monkeypatch):
    import pytest

    from tools import portfolio_ended_series
    from tools import portfolio_model_vs_actual as mva

    monkeypatch.setattr(
        portfolio_ended_series, "_ended_windows", lambda: {"ended": ("2026-12-04", "")}
    )
    cutoff = "2026-12-18"
    mva._refuse_stale("ended", cutoff, [{"end": "2026-12-04"}], [], 7)
    mva._refuse_stale("active", cutoff, [{"end": cutoff}], [], 7)
    for strategy_id, end in (("ended", "2026-11-20"), ("active", "2026-12-04")):
        with pytest.raises(mva.ModelVsActualError, match="stale"):
            mva._refuse_stale(strategy_id, cutoff, [{"end": end}], [], 7)
