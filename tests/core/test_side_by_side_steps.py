"""Independent release-check steps run side by side but fail exactly like the serial path."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import time

import pytest

import portfolio_financial_outcomes as outcomes


def _step(value: str, *, fail: bool = False, wait: float = 0.0) -> str:
    time.sleep(wait)
    if fail:
        raise outcomes.FinancialOutcomeError(value)
    return value


@pytest.fixture(params=["parallel", "one-worker", "synthetic"])
def side(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):
    workers = "1" if request.param == "one-worker" else "2"
    monkeypatch.setenv("QE_REPLAY_WORKERS", workers)
    made = outcomes._SideBySide(parallel=request.param != "synthetic")
    assert (made._pool is not None) == (request.param == "parallel")
    return made


def test_results_come_back_to_their_own_step(side) -> None:
    with side:
        first = side.start(_step, "first", wait=0.2)
        second = side.start(_step, "second")
        assert (second(), first()) == ("second", "first")


def test_a_failure_nobody_waits_for_still_fails_the_check(side) -> None:
    with pytest.raises(outcomes.FinancialOutcomeError, match="unread"):
        with side:
            side.start(_step, "unread", fail=True)


def test_the_earliest_failing_step_is_the_one_reported(side) -> None:
    with pytest.raises(outcomes.FinancialOutcomeError, match="earliest"):
        with side:
            side.start(_step, "earliest", fail=True, wait=0.3)
            later = side.start(_step, "later", fail=True)
            later()


def test_a_later_failure_does_not_hide_the_step_that_failed_first(side) -> None:
    with pytest.raises(outcomes.FinancialOutcomeError, match="first"):
        with side:
            first = side.start(_step, "first", fail=True)
            side.start(_step, "second", fail=True)
            first()


def test_a_started_step_that_failed_wins_over_a_later_inline_failure(side) -> None:
    with pytest.raises(outcomes.FinancialOutcomeError, match="started"):
        with side:
            side.start(_step, "started", fail=True)
            raise outcomes.FinancialOutcomeError("inline")


def test_an_inline_failure_is_kept_when_every_step_passes(side) -> None:
    with pytest.raises(outcomes.FinancialOutcomeError, match="inline"):
        with side:
            side.start(_step, "fine")
            raise outcomes.FinancialOutcomeError("inline")


_HAND_OVER_FAILS = """
import multiprocessing, sys
import portfolio_financial_outcomes as outcomes
if __name__ == "__main__":
    try:
        with outcomes._SideBySide(parallel=True) as side:
            steps = [side.start(lambda: None), side.start(lambda: None)]
            steps[0]()
    except Exception as error:
        print("refused", type(error).__name__)
"""


def test_a_step_that_cannot_be_handed_over_fails_instead_of_hanging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QE_REPLAY_WORKERS", "2")
    monkeypatch.setenv("PYTHONPATH", str(Path(outcomes.__file__).parent))
    script = tmp_path / "hand_over.py"
    script.write_text(_HAND_OVER_FAILS, encoding="utf-8")
    done = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, timeout=60
    )
    assert done.stdout.startswith("refused"), done.stderr


def test_the_pipeline_boundary_can_hand_steps_to_workers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The release step that hung: the verifier as the pipeline itself loads it."""
    from quant_engine.core import pipeline

    monkeypatch.setenv("QE_REPLAY_WORKERS", "2")

    def run(module) -> int:
        with module._SideBySide(parallel=True) as side:
            return side.start(module._replay_worker_count, 1)()

    assert pipeline._with_financial_outcomes_module(run) == 1
