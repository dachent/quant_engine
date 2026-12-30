"""The capture tests build tiny synthetic runs, not a whole release; the inventory has its own tests."""

from pathlib import Path

import pytest

from tools import capture_refresh as cr


@pytest.fixture(autouse=True)
def _no_release_inventory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cr, "INVENTORY", Path("no-inventory"))
    # the last release's gate has its own tests (test_capture_required_list.py)
    monkeypatch.setattr(
        cr.capture_required_list, "check", lambda data_root: Path("no-inventory")
    )
