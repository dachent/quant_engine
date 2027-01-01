"""The capture driver's ingest bundle proves days only when the cash closes to the cent."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
import zero_financing_statements as zf

_ACCOUNT = "account-a"
_PAGE = f"terminal/pages/{_ACCOUNT}/0000.json"


def _bundle(directory: Path, live: str) -> bytes:
    files = {
        "cash-summary.json": {
            "accounts": [{"account_id": _ACCOUNT, "cash_investments_usd": live}]
        },
        _PAGE: {
            "fromDate": "1/1/2026",
            "toDate": "12/28/2026",
            "bookmark": None,
            "brokerageTransactions": [
                {
                    "transactionDate": "11/2/2026",
                    "action": "Cash Dividend",
                    "description": "x",
                    "amount": "$5.00",
                }
            ],
        },
    }
    artifacts = []
    for name, value in files.items():
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        artifacts.append(
            {"path": name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        )
    return json.dumps(
        {
            "artifacts": artifacts,
            "capture": {"capture_date_new_york": "2026-12-28"},
            "transaction_manifest": {"finished_at": "2026-12-28T21:39:00-05:00"},
        }
    ).encode()


def _replay(directory: Path, live: str):
    accounts, read = zf.load_driver_bundle(_bundle(directory, live), directory)
    assert {name for name, _digest, _size in read} == {"cash-summary.json", _PAGE}
    return zf._driver_replay(
        accounts[_ACCOUNT], date(2026, 10, 1), date(2026, 10, 31), Decimal("10.00")
    )


def test_closing_cash_proves_every_day_after_the_statement(tmp_path: Path) -> None:
    replay, why = _replay(tmp_path, "15.00")
    assert why == zf.REPLAY_VERDICT
    assert replay["settled"][date(2026, 11, 1)] == Decimal("10.00")
    assert replay["settled"][date(2026, 12, 24)] == Decimal("15.00")


def test_one_cent_off_proves_nothing(tmp_path: Path) -> None:
    assert _replay(tmp_path, "15.01") == (None, "CAPTURE_CASH_REPLAY_DOES_NOT_CLOSE")


def test_a_changed_file_is_refused(tmp_path: Path) -> None:
    binding = _bundle(tmp_path, "15.00")
    (tmp_path / _PAGE).write_text("{}", encoding="utf-8")
    with pytest.raises(zf.ZeroFinancingError, match="differs"):
        zf.load_driver_bundle(binding, tmp_path)


def test_different_capture_days_warn_and_prove_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    binding = json.loads(_bundle(tmp_path, "15.00"))
    binding["transaction_manifest"]["finished_at"] = "2026-12-29T00:05:00-05:00"
    accounts, _read = zf.load_driver_bundle(json.dumps(binding).encode(), tmp_path)
    assert accounts == {}
    assert "WARNING" in capsys.readouterr().err


def test_history_ending_before_the_capture_warns_and_skips_the_account(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    binding = json.loads(_bundle(tmp_path, "15.00"))
    binding["capture"]["capture_date_new_york"] = "2026-12-29"
    binding["transaction_manifest"]["finished_at"] = "2026-12-29T01:00:00-05:00"
    accounts, _read = zf.load_driver_bundle(json.dumps(binding).encode(), tmp_path)
    assert accounts == {}
    assert _ACCOUNT in capsys.readouterr().err
