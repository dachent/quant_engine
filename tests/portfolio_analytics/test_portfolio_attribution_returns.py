from __future__ import annotations

import csv
from decimal import Decimal
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
from typing import Any

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPOSITORY_ROOT / "tools" / "portfolio_attribution_returns.py"
SPEC = importlib.util.spec_from_file_location(
    "portfolio_attribution_returns", MODULE_PATH
)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("unable to load the attribution return-source assembler")
assembler = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = assembler
SPEC.loader.exec_module(assembler)
Error = assembler.AttributionReturnsError
FIELDS = list(assembler.OUTPUT_FIELDS)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_csv(path: Path, rows: list[dict[str, str]], fields: list[str]) -> Path:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fieldnames=fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    path.write_bytes(buffer.getvalue().encode("utf-8"))
    return path


def _old_source(tmp_path: Path) -> Path:
    rows = []
    for series, base in (("account:a", "0.01"), ("provider:p", "0.02")):
        for day in ("2024-01-02", "2024-01-03", "2024-01-04"):
            rows.append(
                {
                    "series_id": series,
                    "date": day,
                    "return": base,
                    "evidence_layer": "OLD",
                    "version_ref": "old-v",
                    "source_artifact_id": "old-s",
                }
            )
    return _write_csv(tmp_path / "old.csv", rows, FIELDS)


def _perf(tmp_path: Path) -> Path:
    rows = [
        {"Date": "2024-01-01", "Total Equity": "1,000.00", "Cash Added": "0.00"},
        {"Date": "2024-01-02", "Total Equity": "1,020.00", "Cash Added": "0.00"},
        {"Date": "2024-01-03", "Total Equity": "1,140.40", "Cash Added": "100.00"},
        {"Date": "2024-01-04", "Total Equity": "1,151.804", "Cash Added": "0.00"},
    ]
    return _write_csv(
        tmp_path / "perf.csv", rows, ["Date", "Total Equity", "Cash Added"]
    )


def _styles(tmp_path: Path) -> Path:
    rows = [
        {"date": "2024-01-02", "AAA": "0.01", "BBB": "0.03"},
        {"date": "2024-01-03", "AAA": "", "BBB": "0.05"},
        {"date": "2024-01-04", "AAA": "0.02", "BBB": "0.04"},
    ]
    return _write_csv(tmp_path / "styles.csv", rows, ["date", "AAA", "BBB"])


def _spec(tmp_path: Path) -> dict[str, Any]:
    old, perf, styles = (_old_source(tmp_path), _perf(tmp_path), _styles(tmp_path))
    identity = {"evidence_layer": "L", "version_ref": "v", "source_artifact_id": "s"}
    return {
        "as_of_date": "2024-02-01",
        "method": "fixture",
        "members": [
            {
                "kind": "carry",
                "path": str(old),
                "sha256": _sha(old),
                "series_ids": ["account:a"],
            },
            {
                "kind": "equity_curve",
                "path": str(perf),
                "sha256": _sha(perf),
                "date_column": "Date",
                "equity_column": "Total Equity",
                "flow_column": "Cash Added",
                "series_id": "provider:p",
                **identity,
                "replaces_from": {
                    "path": str(old),
                    "sha256": _sha(old),
                    "series_id": "provider:p",
                },
            },
            {
                "kind": "csv_series",
                "path": str(styles),
                "sha256": _sha(styles),
                "date_column": "date",
                "value_columns": ["AAA", "BBB"],
                "series_id": "benchmark:mix",
                **identity,
            },
        ],
    }


def _run(
    tmp_path: Path, spec: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    out = tmp_path / "out"
    result = assembler.assemble(spec_path, out)
    rows = list(
        csv.DictReader(io.StringIO((out / "attribution-returns.csv").read_text()))
    )
    return result, rows


def _series(rows: list[dict[str, str]], series_id: str) -> dict[str, Decimal]:
    return {
        r["date"]: Decimal(r["return"]) for r in rows if r["series_id"] == series_id
    }


def test_assembles_every_member_kind_with_the_governed_columns(tmp_path: Path) -> None:
    result, rows = _run(tmp_path, _spec(tmp_path))
    assert list(rows[0]) == FIELDS
    assert _series(rows, "account:a") == {
        d: Decimal("0.01") for d in ("2024-01-02", "2024-01-03", "2024-01-04")
    }
    equity = _series(rows, "provider:p")
    assert equity["2024-01-02"] == Decimal("0.02")
    assert equity["2024-01-03"] == Decimal("0.02")  # (1140.40 - 100) / 1020 - 1
    assert abs(equity["2024-01-04"] - Decimal("0.01")) < Decimal("1e-12")
    mix = _series(rows, "benchmark:mix")
    assert mix == {"2024-01-02": Decimal("0.02"), "2024-01-04": Decimal("0.03")}
    assert [s["series_id"] for s in result["series"]][:2] == ["account:a", "provider:p"]


def test_manifest_pins_inputs_and_discloses_the_difference_from_a_replaced_series(
    tmp_path: Path,
) -> None:
    _run(tmp_path, _spec(tmp_path))
    manifest = json.loads((tmp_path / "out" / "source-manifest.json").read_text())
    assert manifest["verification"] == "VERIFIED"
    assert manifest["derived"]["sha256"] == _sha(
        tmp_path / "out" / "attribution-returns.csv"
    )
    reports = {
        r.get("replaced_series_id"): r["difference_from_replaced"]
        for r in manifest["member_reports"]
        if "difference_from_replaced" in r
    }
    diff = reports["provider:p"]
    assert diff["common_dates"] == 3
    assert diff["dates_with_difference_over_threshold"] == 1  # 2024-01-04: 0.02 vs 0.01
    assert Decimal(diff["max_abs_difference"]) == Decimal("0.01")
    assert {a["sha256"] for a in manifest["artifacts"]} >= {_sha(tmp_path / "old.csv")}


def test_refuses_an_input_whose_bytes_differ_from_the_pin(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    (tmp_path / "styles.csv").write_bytes(b"date,AAA,BBB\n2024-01-02,0.5,0.5\n")
    with pytest.raises(Error, match="pinned sha256"):
        _run(tmp_path, spec)


def test_refuses_a_replacement_that_moves_beyond_the_declared_limit(
    tmp_path: Path,
) -> None:
    spec = _spec(tmp_path)
    spec["members"][1]["max_abs_difference"] = "0.001"
    with pytest.raises(Error, match="differs from the replaced series"):
        _run(tmp_path, spec)


def test_refuses_duplicate_dates_and_changing_identity(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    duplicate = dict(spec["members"][2])
    duplicate["series_id"] = "account:a"
    spec["members"].append(duplicate)
    with pytest.raises(Error, match="duplicate dates|identity changes"):
        _run(tmp_path, spec)


def test_refuses_carrying_a_series_the_source_lacks_and_unknown_kinds(
    tmp_path: Path,
) -> None:
    spec = _spec(tmp_path)
    spec["members"][0]["series_ids"] = ["account:missing"]
    with pytest.raises(Error, match="absent"):
        _run(tmp_path, spec)
    spec = _spec(tmp_path)
    spec["members"][0]["kind"] = "magic"
    with pytest.raises(Error, match="unknown member kind"):
        _run(tmp_path, spec)


def test_restating_is_byte_identical_and_refuses_a_conflicting_existing_output(
    tmp_path: Path,
) -> None:
    spec = _spec(tmp_path)
    first, _rows = _run(tmp_path, spec)
    second, _rows = _run(tmp_path, spec)
    assert first == second
    (tmp_path / "out" / "attribution-returns.csv").write_bytes(b"x")
    with pytest.raises(Error, match="different bytes"):
        _run(tmp_path, spec)


def test_rows_after_the_declared_as_of_date_are_not_admitted(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    spec["as_of_date"] = "2024-01-03"
    _result, rows = _run(tmp_path, spec)
    assert max(r["date"] for r in rows) == "2024-01-03"
    manifest = json.loads((tmp_path / "out" / "source-manifest.json").read_text())
    assert any(r["rows_after_as_of_date_dropped"] for r in manifest["member_reports"])


def test_no_member_kind_reads_a_workbook(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    spec["members"][0]["kind"] = "xlsx_column"
    with pytest.raises(Error, match="unknown member kind"):
        _run(tmp_path, spec)


def _crypto(tmp_path: Path, drop: tuple[str, str] | None = None) -> Path:
    closes = {
        "AAA": {
            "2024-01-01": 100,
            "2024-01-02": 110,
            "2024-01-03": 99,
            "2024-01-04": 99,
        },
        "BBB": {"2024-01-01": 10, "2024-01-02": 10, "2024-01-03": 12, "2024-01-04": 6},
    }
    rows = [
        {"Ticker": ticker, "Date": f"{day}T00:00:00", "Close": close}
        for ticker, series in closes.items()
        for day, close in series.items()
        if (ticker, day) != drop
    ]
    path = tmp_path / "crypto.json"
    path.write_text(json.dumps({"rows": rows}), encoding="utf-8")
    return path


def _blend_spec(tmp_path: Path, crypto: Path) -> dict[str, Any]:
    return {
        "as_of_date": "2024-02-01",
        "method": "fixture",
        "members": [
            {
                "kind": "close_blend",
                "path": str(crypto),
                "sha256": _sha(crypto),
                "tickers": ["AAA", "BBB"],
                "series_id": "benchmark:crypto",
                "evidence_layer": "L",
                "version_ref": "v",
                "source_artifact_id": "s",
            }
        ],
    }


def test_close_blend_is_the_daily_rebalanced_mean_of_calendar_day_returns(
    tmp_path: Path,
) -> None:
    _, rows = _run(tmp_path, _blend_spec(tmp_path, _crypto(tmp_path)))
    blend = _series(rows, "benchmark:crypto")
    assert blend == {
        "2024-01-02": Decimal("0.05"),  # (110/100-1 + 10/10-1) / 2
        "2024-01-03": Decimal("0.05"),  # (99/110-1 + 12/10-1) / 2 = (-0.1+0.2)/2
        "2024-01-04": Decimal("-0.25"),  # (0 + (6/12-1)) / 2
    }


def test_close_blend_never_bridges_a_missing_day(tmp_path: Path) -> None:
    crypto = _crypto(tmp_path, drop=("AAA", "2024-01-03"))
    _, rows = _run(tmp_path, _blend_spec(tmp_path, crypto))
    # AAA has no return on 01-03 (no close) or 01-04 (no close the day before)
    assert set(_series(rows, "benchmark:crypto")) == {"2024-01-02"}


def test_close_blend_refuses_a_single_ticker_and_an_absent_ticker(
    tmp_path: Path,
) -> None:
    crypto = _crypto(tmp_path)
    one = _blend_spec(tmp_path, crypto)
    one["members"][0]["tickers"] = ["AAA"]
    with pytest.raises(Error, match="two or more tickers"):
        _run(tmp_path, one)
    absent = _blend_spec(tmp_path, crypto)
    absent["members"][0]["tickers"] = ["AAA", "ZZZ"]
    with pytest.raises(Error, match="no closes for ZZZ"):
        _run(tmp_path, absent)


def test_close_blend_keeps_the_digits_of_a_fractional_close(tmp_path: Path) -> None:
    """A JSON float must not pass through binary floating point."""

    rows = [
        {"Ticker": "AAA", "Date": "2024-01-01", "Close": "100.00000000000000000001"},
        {"Ticker": "AAA", "Date": "2024-01-02", "Close": "100.00000000000000000002"},
        {"Ticker": "BBB", "Date": "2024-01-01", "Close": "10"},
        {"Ticker": "BBB", "Date": "2024-01-02", "Close": "10"},
    ]
    text = (
        json.dumps({"rows": rows})
        .replace('"100.00000000000000000001"', "100.00000000000000000001")
        .replace('"100.00000000000000000002"', "100.00000000000000000002")
    )
    crypto = tmp_path / "crypto.json"
    crypto.write_text(text, encoding="utf-8")
    _, out = _run(tmp_path, _blend_spec(tmp_path, crypto))
    value = _series(out, "benchmark:crypto")["2024-01-02"]
    assert value > 0
    assert abs(value - Decimal("1E-22") / 2) < Decimal("1E-30")


def test_close_blend_refuses_tickers_that_are_not_a_list(tmp_path: Path) -> None:
    spec = _blend_spec(tmp_path, _crypto(tmp_path))
    spec["members"][0]["tickers"] = "AAABBB"
    with pytest.raises(Error, match="tickers must be a list"):
        _run(tmp_path, spec)


def test_first_date_leaves_out_a_provider_files_earlier_rows(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    spec["members"][2]["first_date"] = "2024-01-03"
    _, rows = _run(tmp_path, spec)
    assert _series(rows, "benchmark:mix") == {"2024-01-04": Decimal("0.03")}
