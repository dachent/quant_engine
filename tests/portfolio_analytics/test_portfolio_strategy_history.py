from __future__ import annotations

from datetime import date, datetime, timedelta
import hashlib
import importlib.util
import csv
import io
import json
from pathlib import Path
import subprocess
import sys
from typing import Any
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from quant_engine.core.contracts import assert_no_absolute_locators
import pyarrow as pa
import pyarrow.parquet as pq
import xlsxwriter


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
MODULE_PATH = REPOSITORY_ROOT / "tools" / "portfolio_strategy_history.py"
SPEC = importlib.util.spec_from_file_location("portfolio_strategy_history", MODULE_PATH)
if SPEC is None or SPEC.loader is None:
    raise RuntimeError("unable to load portfolio strategy-history builder")
history = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = history
SPEC.loader.exec_module(history)


def _grizzly(path: Path) -> None:
    workbook = xlsxwriter.Workbook(path)
    sheet = workbook.add_worksheet("Simulation")
    sheet.write_row(0, 0, ["date", "day_ret"])
    start = datetime(2010, 1, 1)
    for index in range(1_001):
        sheet.write_datetime(index + 1, 0, start + timedelta(days=index))
        sheet.write_number(index + 1, 1, 0.001 if index else 0)
    workbook.close()


def _grizzly_original_futures(path: Path) -> None:
    workbook = xlsxwriter.Workbook(path)
    sheet = workbook.add_worksheet("Sheet1")
    sheet.write_row(
        0,
        0,
        [
            "Date (EST)",
            "Action",
            "SPX",
            "Prev Price",
            "Profit / Loss",
            "PnL %",
            "Model",
            "Buy & Hold",
        ],
    )
    start = datetime(2010, 1, 1)
    model = 100.0
    for index in range(100):
        model *= 1.001
        sheet.write_row(
            index + 1,
            0,
            [
                start + timedelta(days=index),
                "BUY" if index % 2 == 0 else "SELL",
                1_000 + index,
                999 + index,
                1,
                0.001,
                model,
                100 + index,
            ],
        )
    workbook.close()


def _tt(path: Path) -> None:
    slugs = [
        "tt-hokey-pokey",
        "tt-mach-3-v3",
        "tt-mean-kitty-v2",
        "tt-quick-change-v2",
        "tt-vix-spritz-aggro-v3",
        "tt-hot-sauce",
    ]
    workbook = xlsxwriter.Workbook(path)
    index_sheet = workbook.add_worksheet("Index")
    index_sheet.write_row(0, 4, ["strategy", "period", "allocation"])
    for index, slug in enumerate(slugs, start=1):
        index_sheet.write_row(index, 4, [slug, 2, 1 / 6])
    raw = workbook.add_worksheet("raw_ttdata")
    raw.write_row(0, 0, ["Date", *[f"Current ({slug})" for slug in slugs]])
    start = datetime(2010, 1, 1)
    levels = [1_000.0] * 6
    for index in range(1_002):
        raw.write_datetime(index + 1, 0, start + timedelta(days=index))
        if index:
            levels = [
                level * (1 + 0.001 * (offset + 1))
                for offset, level in enumerate(levels)
            ]
        raw.write_row(index + 1, 1, levels)
    workbook.close()


def _qsi_appendix(path: Path) -> None:
    workbook = xlsxwriter.Workbook(path)
    sheet = workbook.add_worksheet("Stratum 3x")
    sheet.write_row(0, 0, ["Fund Ticker", "Fund Name", "Fund Role", "Alternatives"])
    start = datetime(2025, 1, 3)
    for index in range(30):
        sheet.write(
            index * 0 + 0,
            index + 4,
            (start + timedelta(days=7 * index)).strftime("%Y-%m-%d"),
        )
    sheet.write(4, 0, "Stratum 3x Return")
    sheet.write_row(5, 0, ["SPXL", "Synthetic", "US equity beta", None])
    for index in range(30):
        sheet.write_number(4, index + 4, 0.01)
        sheet.write_number(5, index + 4, 1.0)
    workbook.close()


def _qsi_subscription_archive(path: Path) -> None:
    embedded = io.BytesIO()
    workbook = xlsxwriter.Workbook(embedded, {"in_memory": True})
    sheet = workbook.add_worksheet("Sheet 1")
    sheet.write_row(
        0,
        0,
        [
            "Week Start Date",
            "Week End Date",
            "Bench Returns (SPY)",
            "Stratum Returns (With Slippage)",
            "Stratum Returns (No Slippage)",
            "Bench Growth (SPY)",
            "Stratum Growth (With Slippage)",
            "Stratum Label",
            "Weight Allocations",
        ],
    )
    start = datetime(2013, 10, 21)
    for index in range(500):
        week_start = start + timedelta(days=7 * index)
        sheet.write_datetime(index + 1, 0, week_start)
        sheet.write_datetime(index + 1, 1, week_start + timedelta(days=4))
        sheet.write_number(index + 1, 2, 0.005)
        sheet.write_number(index + 1, 3, 0.01)
        sheet.write_number(index + 1, 4, 0.01)
        sheet.write_number(index + 1, 5, 1.0)
        sheet.write_number(index + 1, 6, 1.0)
        sheet.write(index + 1, 7, "SPXL")
        sheet.write(index + 1, 8, "1")
    workbook.close()
    original = ZipFile(io.BytesIO(embedded.getvalue()))
    repaired = io.BytesIO()
    with original, ZipFile(repaired, "w", ZIP_DEFLATED) as rewritten:
        for name in original.namelist():
            content = original.read(name)
            if name == "xl/worksheets/sheet1.xml":
                text = content.decode("utf-8")
                start_index = text.index("<dimension ")
                end_index = text.index("/>", start_index) + 2
                content = (
                    text[:start_index] + '<dimension ref="A1"/>' + text[end_index:]
                ).encode("utf-8")
            rewritten.writestr(name, content)
    member = (
        "Quanta 72 Paid Sub Files/Backtest Folder/Backtest Tradelog/"
        "Stratum_vs_SPY_Weekly_Returns 2013 to 2024.xlsx"
    )
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr(member, repaired.getvalue())


def _qsi_current_archive(path: Path, *, revised: bool = False) -> None:
    embedded = io.BytesIO()
    workbook = xlsxwriter.Workbook(embedded, {"in_memory": True})
    sheet = workbook.add_worksheet("Stratum Data Combined")
    sheet.write_row(
        0,
        0,
        [
            "Week Ending Date",
            "Stratum 3x Returns",
            "Stratum 3x Returns (with slippage)",
            "Stratum 3x Label",
            "allocation_reference",
        ],
    )
    start = datetime(2023, 1, 6) if revised else datetime(2025, 1, 3)
    count = (datetime(2026, 9, 18) - start).days // 7 + 1 if revised else 30
    for index in range(count):
        sheet.write_datetime(index + 1, 0, start + timedelta(days=7 * index))
        sheet.write_number(index + 1, 1, 0.01 if revised else 0.011)
        sheet.write_number(index + 1, 2, 0.012 if revised else 0.01)
        sheet.write(index + 1, 3, "SPXL" if revised else "SPXL / BIL")
        sheet.write(index + 1, 4, "1" if revised else "0.75 / 0.25")
    workbook.close()
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.writestr(
            "Quanta 72 Paid Sub Files/Weekly_File_Drops/stratum_data_combined.xlsx",
            embedded.getvalue(),
        )


def _qsi_prices(path: Path) -> None:
    path.mkdir()
    start = datetime(2013, 10, 18)
    end = datetime(2025, 8, 1)
    gross = 1.01 ** (1 / 5)
    level = 100.0
    rows = []
    observed = start
    while observed <= end:
        if observed.weekday() < 5:
            rows.append((observed.strftime("%Y-%m-%d"), level))
            level *= gross
        observed += timedelta(days=1)
    with (path / "SPXL.csv").open("w", encoding="utf-8", newline="") as handle:
        writer = history.csv.writer(handle, lineterminator="\n")
        writer.writerow(["Date", "Open", "High", "Low", "Close", "Volume"])
        for observed, close in reversed(rows):
            writer.writerow([observed, close, close, close, close, 1_000])


def _qsi_price_extension(path: Path, price_root: Path) -> None:
    """Synthetic adjusted prices continue the retained, constant weekly path."""
    with (price_root / "SPXL.csv").open(encoding="utf-8") as handle:
        latest = next(history.csv.DictReader(handle))
    observed = date.fromisoformat(latest["Date"])
    level = float(latest["Close"])
    rows = []
    while observed < date(2026, 9, 17):
        observed += timedelta(days=1)
        if observed.weekday() < 5:
            level *= 1.01 ** (1 / 5)
            rows.append({"Ticker": "SPXL", "Date": str(observed), "Close": level})
    path.write_text(
        json.dumps(
            {
                "provider": "yahoo",
                "transport": "yfinance",
                "dataset": "history",
                "rows": rows,
            }
        ),
        encoding="utf-8",
    )


def _p123_generation(path: Path) -> None:
    tables = path / "tables"
    tables.mkdir(parents=True)
    exact_id = "exact-eu-model"
    files = {
        "har_managed_metadata.parquet": pa.Table.from_pylist(
            [
                {
                    "name": "Based on EU multifactor microcap model",
                    "assetName": "EU multifactor microcap model",
                    "assetUid": exact_id,
                    "portfolioUid": "exact-eu-live-book",
                    "isAccountLive": "True",
                    "currency": "USD",
                    "inceptionDt": "2025-11-12",
                    "strategyTotalHoldCount": "13",
                    "posCnt": "13",
                },
                {
                    "name": "Based on EU multifactor microcap model",
                    "assetName": "EU multifactor microcap model",
                    "assetUid": exact_id,
                    "portfolioUid": "exact-eu-live-book",
                    "isAccountLive": "True",
                    "currency": "USD",
                    "inceptionDt": "2025-11-12",
                    "strategyTotalHoldCount": "13",
                    "posCnt": "13",
                },
                {
                    "name": "Based on EU multifactor microcap model",
                    "assetName": "EU multifactor microcap model",
                    "assetUid": exact_id,
                    "portfolioUid": "exact-eu-live-book",
                    "isAccountLive": "True",
                    "currency": "USD",
                    "inceptionDt": "2025-11-12",
                    "strategyTotalHoldCount": "13",
                    "posCnt": "13",
                },
            ]
        ),
        "har_equity_curve.parquet": pa.Table.from_pylist(
            [
                {
                    "_entity_id": exact_id,
                    "Date": "2025-11-13",
                    "Total Equity": "100",
                    "Cash Added": "100",
                    "# Positions": "13",
                },
                {
                    "_entity_id": exact_id,
                    "Date": "2025-11-14",
                    "Total Equity": "101",
                    "Cash Added": "101",
                    "# Positions": "13",
                },
                {
                    "_entity_id": exact_id,
                    "Date": "2025-11-17",
                    "Total Equity": "99",
                    "Cash Added": "99",
                    "# Positions": "13",
                },
                {
                    "_entity_id": "different-eu-book",
                    "Date": "1999-01-01",
                    "# Positions": "100",
                    "Total Equity": "100",
                    "Cash Added": "0",
                },
            ]
        ),
        "har_managed_performance.parquet": pa.Table.from_pylist(
            [
                {"_entity_id": exact_id, "field": field, "value": value}
                for field, value in (
                    # Real Portfolio123 markers are small day codes unrelated
                    # to the level.  Setting the marker to ``level - 100``
                    # makes reading it as a percentage arithmetically identical
                    # to reading the level, which is how the marker survived as
                    # the emitted series.  These markers keep the two apart.
                    ("data", json.dumps([[0, 100, 100], [1, 101, 101], [3, 99, 99]])),
                    ("date", "2025-11-13"),
                    ("dateLast", "2025-11-17"),
                    (
                        "panels",
                        json.dumps(
                            [
                                {
                                    "graphs": [
                                        {"idx": 0, "s": "Strategy"},
                                        {"idx": 1, "s": "Total Value"},
                                    ]
                                }
                            ]
                        ),
                    ),
                )
            ]
        ),
        "returns_daily.parquet": pa.table(
            {
                "entity_id": pa.array([], type=pa.string()),
                "period_date": pa.array([], type=pa.string()),
                "model_return": pa.array([], type=pa.string()),
            }
        ),
        "strategy_registry.parquet": pa.Table.from_pylist(
            [
                {
                    "entity_id": "different-eu-book",
                    "canonical_name": "Multifactor Europe - Different Book",
                }
            ]
        ),
    }
    artifacts = []
    for name, table in files.items():
        target = tables / name
        pq.write_table(table, target)
        digest, size = history._sha256(target)
        artifacts.append(
            {
                "artifact_id": f"tables/{name}",
                "sha256": digest,
                "size_bytes": size,
            }
        )
    (path / "generation.json").write_text(
        json.dumps(
            {
                "artifacts": artifacts,
                "generation_id": "e" * 64,
                "verification": "VERIFIED",
            }
        ),
        encoding="utf-8",
    )


def _bundle_inputs(tmp_path: Path) -> dict[str, Path]:
    """The minimum retained-source set `build_bundle` requires."""
    grizzly = tmp_path / "grizzly.xlsx"
    tt = tmp_path / "tt.xlsx"
    qsi_archive = tmp_path / "qsi.zip"
    qsi_appendix = tmp_path / "qsi.xlsx"
    qsi_prices = tmp_path / "qsi-prices"
    volatis = tmp_path / "volatis.csv"
    _grizzly(grizzly)
    _tt(tt)
    _qsi_subscription_archive(qsi_archive)
    _qsi_appendix(qsi_appendix)
    _qsi_prices(qsi_prices)
    volatis.write_text(
        "\n".join(
            [
                "time,value,cost_basis,profit_loss",
                "10/15/2024,990,1000,-0.01",
                "10/16/2024,1000,1000,0",
                "10/17/2024,1010,1000,0.01",
                "08/04/2026,1100,1000,0.1",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return {
        "grizzly_workbook": grizzly,
        "tt_workbook": tt,
        "qsi_subscription_archive": qsi_archive,
        "qsi_appendix_workbook": qsi_appendix,
        "qsi_price_root": qsi_prices,
        "volatis_pricehistory_csv": volatis,
    }


def test_build_bundle_wires_all_retained_strategy_histories(tmp_path: Path) -> None:
    grizzly = tmp_path / "grizzly.xlsx"
    tt = tmp_path / "tt.xlsx"
    qsi_archive = tmp_path / "qsi.zip"
    qsi_appendix = tmp_path / "qsi.xlsx"
    qsi_prices = tmp_path / "qsi-prices"
    volatis = tmp_path / "volatis.csv"
    p123 = tmp_path / "p123-generation"
    _grizzly(grizzly)
    _tt(tt)
    _qsi_subscription_archive(qsi_archive)
    _qsi_appendix(qsi_appendix)
    _qsi_prices(qsi_prices)
    _p123_generation(p123)
    volatis.write_text(
        "time,value,cost_basis,profit_loss\n"
        "10/15/2024,990,1000,-0.01\n"
        "10/16/2024,1000,1000,0\n"
        "10/17/2024,1010,1000,0.01\n"
        "08/04/2026,1100,1000,0.1\n",
        encoding="utf-8",
    )

    returns_content, manifest_content = history.build_bundle(
        grizzly_workbook=grizzly,
        tt_workbook=tt,
        qsi_subscription_archive=qsi_archive,
        qsi_appendix_workbook=qsi_appendix,
        qsi_price_root=qsi_prices,
        volatis_pricehistory_csv=volatis,
        portfolio123_generation_root=p123,
        as_of_date="2026-08-03",
    )
    manifest = json.loads(manifest_content)
    rows = list(history.csv.DictReader(io.StringIO(returns_content.decode("utf-8"))))

    assert manifest["verification"] == "VERIFIED"
    assert manifest["builder"] == "portfolio-strategy-history"
    assert manifest["builder_version"] == "1.7.0"
    assert {item["series_id"] for item in manifest["series"]} == {
        "GrizzlyBears VTMA",
        "QSI",
        "TT Portfolio",
    }
    assert {row["evidence_layer"] for row in rows} == {"BACKTEST"}
    assert (
        len([row for row in rows if row["series_id"] == "GrizzlyBears VTMA"]) == 1_001
    )
    assert len([row for row in rows if row["series_id"] == "TT Portfolio"]) == 1_001
    qsi_rows = [row for row in rows if row["series_id"] == "QSI"]
    assert len(qsi_rows) == 2_650
    qsi_manifest = next(
        item for item in manifest["series"] if item["series_id"] == "QSI"
    )
    assert qsi_manifest["exact_weekly_observations"] == 530
    assert (
        qsi_manifest["daily_reconstruction_validation"]["price_shape_correlation"]
        > 0.999
    )
    dispositions = {
        item["series_id"]: item for item in manifest["history_dispositions"]
    }
    assert dispositions["EU [P123]"]["status"] == (
        "CAPTURED_EXACT_CONNECTED_MODEL_PROVIDER_LIVE_TRANSFORM_DERIVED_NOT_ADMITTED"
    )
    assert dispositions["EU [P123]"]["required_for_analysis"] is True
    assert dispositions["EU [P123]"]["exact_equity_curve_rows"] == 3
    assert dispositions["EU [P123]"]["provider_live"] == {
        "cash_added_semantics": "UNRESOLVED_NOT_USED_IN_RETURN_FORMULA",
        # Levels 100 -> 101 -> 99 compound to -1%.  Reading the leading markers
        # 0/1/3 as percentages instead compounds to +3%.
        "cumulative_return": "-0.01",
        "equity_overlap_observations": 3,
        "observed_end": "2025-11-17",
        "observed_start": "2025-11-14",
        "raw_observations": 3,
        "return_observations": 2,
        "transform_id": "P123_MANAGED_STRATEGY_PERFORMANCE_LEVEL_TO_RETURN_V1",
    }
    assert (
        dispositions["EU [P123]"]["retained_but_not_admitted"][0]["return_observations"]
        == 1
    )
    assert dispositions["Volatis Strategy"]["status"] == (
        "CAPTURED_PROVIDER_LIVE_NOT_BACKTEST"
    )
    assert dispositions["Volatis Strategy"]["history_status"] == (
        "UNAVAILABLE_BACKTEST_NOT_PROVED"
    )
    assert dispositions["Volatis Strategy"]["observed_end"] == "2024-10-17"
    assert dispositions["Volatis Strategy"]["provider_live_return_observations"] == 3
    assert dispositions["Volatis Strategy"]["source_observed_end"] == "2026-08-04"
    assert dispositions["Volatis Strategy"]["source_rows_excluded_after_as_of"] == 1
    echotrade = dispositions["Growth at Market Pivot Points [EchoTrade]"]
    assert echotrade["required_for_analysis"] is False
    assert echotrade["history_status"] == "RETAINED_REJECTED_HISTORY_DEPRECATED"
    assert echotrade["status"] == "DEPRECATED_RETAINED_REJECTED_HISTORY_BY_GOVERNANCE"
    assert echotrade["strategy_version"] == (
        "echotrade-deprecated-retained-rejected-history:2026-08-29"
    )
    assert echotrade["reason"] == (
        "EchoTrade is deprecated; retained event-only history is rejected "
        "as non-daily account-live evidence."
    )
    assert (
        dispositions["[Composer] - The Holy Grail (Buy Copy)"]["required_for_analysis"]
        is False
    )


def test_p123_conflicting_connected_model_metadata_fails_closed(
    tmp_path: Path,
) -> None:
    generation = tmp_path / "p123-generation"
    _p123_generation(generation)
    metadata_path = generation / "tables" / "har_managed_metadata.parquet"
    metadata = pq.read_table(metadata_path).to_pylist()
    conflicting = dict(metadata[0])
    conflicting["portfolioUid"] = "conflicting-live-book"
    pq.write_table(pa.Table.from_pylist([*metadata, conflicting]), metadata_path)

    digest, size = history._sha256(metadata_path)
    manifest_path = generation / "generation.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    artifact = next(
        row
        for row in manifest["artifacts"]
        if row["artifact_id"] == "tables/har_managed_metadata.parquet"
    )
    artifact["sha256"] = digest
    artifact["size_bytes"] = size
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(
        history.StrategyHistoryError,
        match="connected EU model metadata is not unique",
    ):
        history._p123_history_dispositions(generation)


def test_grizzly_lineage_separates_futures_design_from_live_spxl(
    tmp_path: Path,
) -> None:
    original = tmp_path / "original-futures.xlsx"
    spx = tmp_path / "using-spx.xlsx"
    spy = tmp_path / "using-spy.xlsx"
    spxl = tmp_path / "using-spxl.xlsx"
    _grizzly_original_futures(original)
    for path in (spx, spy, spxl):
        _grizzly(path)

    rows, definition = history._grizzly(
        spxl,
        original_design_workbook=original,
        spx_workbook=spx,
        spy_workbook=spy,
    )

    lineage = definition["implementation_lineage"]
    layers = {item["layer_id"]: item for item in lineage["layers"]}
    assert len(rows) == 1_001
    assert lineage["design_analysis_binding"] == "FUTURES_DESIGN"
    assert lineage["current_live_implementation"]["instrument"] == "SPXL"
    assert layers["FUTURES_DESIGN"]["instrument"] == "S&P_500_FUTURES"
    assert layers["SPY_BACKTEST"]["status"].startswith("ACCEPTED_COMPARATIVE")
    assert layers["SPXL_BACKTEST"]["status"] == (
        "ADMITTED_CURRENT_PORTFOLIO_IMPLEMENTATION_HISTORY"
    )
    assert "FUTURES_DESIGN" in definition["compatibility_basis"]


def test_blank_qsi_history_fails_loud(tmp_path: Path) -> None:
    path = tmp_path / "blank.xlsx"
    workbook = xlsxwriter.Workbook(path)
    sheet = workbook.add_worksheet("Stratum 3x")
    sheet.write(0, 0, "Week Ending Date")
    workbook.close()

    with pytest.raises(history.StrategyHistoryError, match="return row is missing"):
        history._qsi_appendix_weeks(path)


def test_qsi_current_archive_is_newer_overlap_authority(tmp_path: Path) -> None:
    current = tmp_path / "qsi-current.zip"
    _qsi_current_archive(current)

    weeks, archive_source, member_source = history._qsi_current_archive_weeks(current)
    prior = [
        {
            **row,
            "exact_return": row["exact_return"] - history.Decimal("0.001"),
        }
        for row in weeks
    ]
    revision = history._qsi_revision_validation(prior, weeks, "test")

    assert len(weeks) == 30
    assert weeks[0]["weights"] == {
        "SPXL": history.Decimal("0.75"),
        "BIL": history.Decimal("0.25"),
    }
    assert archive_source["source_id"] == "qsi-current-paid-subscription-archive"
    assert member_source["source_id"] == "qsi-current-exact-weekly-model-path"
    assert revision["accepted_authority"] == "NEWER_CURRENT_ARCHIVE"
    assert revision["overlap_observations"] == 30
    assert revision["max_abs_return_revision"] == pytest.approx(0.001)


def _verify_refreshed(
    bundle_root: Path,
    *,
    manifest: object | None = None,
    returns: object | None = None,
) -> dict[str, object]:
    """Verify a refresh bundle using the locators its producer wrote beside it.

    The receipt no longer carries paths -- it is embedded in a portable artifact -- so the
    producer records them in an unhashed sidecar and the producer-side verifier is handed
    them. Reading the sidecar here also exercises it.
    """
    sidecar = json.loads((bundle_root / "sources.local.json").read_bytes())
    return history.verify_qsi_refresh_bundle(
        manifest if manifest is not None else bundle_root / "manifest.json",
        returns if returns is not None else bundle_root / "returns.csv",
        sources={key: Path(value) for key, value in sidecar["sources"].items()},
        seed_manifest_path=Path(sidecar["accepted_predecessor"]["manifest_path"]),
        seed_returns_path=Path(sidecar["accepted_predecessor"]["returns_path"]),
    )


def test_qsi_refresh_replaces_only_pre_live_qsi_and_rejects_a_tampered_seed(
    tmp_path: Path,
) -> None:
    """A source revision is a bounded replacement, not a history equivalence claim."""

    inputs = _bundle_inputs(tmp_path)
    current = tmp_path / "qsi-current.zip"
    extension = tmp_path / "qsi-extension.json"
    _qsi_current_archive(current, revised=True)
    _qsi_price_extension(extension, inputs["qsi_price_root"])

    retained_root = tmp_path / "retained"
    retained = history.write_bundle(
        retained_root,
        **inputs,
        as_of_date="2026-09-17",
        live_inceptions={"QSI": "2026-01-05"},
    )
    retained_path = Path(str(retained["destination"]))

    refreshed = history.write_qsi_refresh_bundle(
        tmp_path / "refreshed",
        retained_manifest_path=retained_path / "manifest.json",
        retained_returns_path=retained_path / "returns.csv",
        qsi_subscription_archive=inputs["qsi_subscription_archive"],
        qsi_current_subscription_archive=current,
        qsi_appendix_workbook=inputs["qsi_appendix_workbook"],
        qsi_price_root=inputs["qsi_price_root"],
        price_extension_json=extension,
        as_of_date="2026-09-17",
    )
    refreshed_path = Path(str(refreshed["destination"]))
    manifest = json.loads(
        (refreshed_path / "manifest.json").read_text(encoding="utf-8")
    )
    seed_manifest = json.loads((retained_path / "manifest.json").read_bytes())
    for key in (
        "history_dispositions",
        "live_inceptions_applied",
        "live_inceptions_not_in_bundle",
    ):
        assert manifest[key] == seed_manifest[key]
    assert [row for row in manifest["series"] if row["series_id"] != "QSI"] == [
        row for row in seed_manifest["series"] if row["series_id"] != "QSI"
    ]
    retained_rows = list(
        history.csv.DictReader(
            (retained_path / "returns.csv").read_text(encoding="utf-8").splitlines()
        )
    )
    refreshed_rows = list(
        history.csv.DictReader(
            (refreshed_path / "returns.csv").read_text(encoding="utf-8").splitlines()
        )
    )

    assert manifest["qsi_source_revision"]["schema_version"] == 2
    # The receipt is embedded in a portable artifact, so no value in it may name a path
    # only this machine can resolve. Asserted structurally rather than by token, because
    # the original guard's token list had no /tmp/ and so passed on Linux exactly when the
    # leak escaped detection.
    assert_no_absolute_locators(
        manifest["qsi_source_revision"], field_name="qsi refresh receipt"
    )
    sidecar = json.loads((refreshed_path / "sources.local.json").read_bytes())
    assert sidecar["bundle_id"] == manifest["bundle_id"]
    assert Path(sidecar["accepted_predecessor"]["manifest_path"]).is_absolute()
    assert (
        manifest["qsi_source_revision"]["accepted_predecessor"]["bundle_id"]
        == retained["bundle_id"]
    )
    assert {
        tuple(sorted(row.items()))
        for row in refreshed_rows
        if row["series_id"] != "QSI"
    } == {
        tuple(sorted(row.items())) for row in retained_rows if row["series_id"] != "QSI"
    }
    assert all(
        row["date"] < "2026-01-05"
        for row in refreshed_rows
        if row["series_id"] == "QSI"
    )
    definition = next(row for row in manifest["series"] if row["series_id"] == "QSI")
    assert definition["observed_end"] == "2026-01-02"
    assert definition["source_observed_end"] == "2026-09-18"
    assert definition["source_rows_excluded_after_as_of"] == 1
    weekly = [
        row
        for row in refreshed_rows
        if row["series_id"] == "QSI" and "2025-12-29" <= row["date"] <= "2026-01-02"
    ]
    compounded = history.Decimal(1)
    for row in weekly:
        compounded *= 1 + history.Decimal(row["return"])
    assert float(compounded - 1) == pytest.approx(0.012, abs=1e-12)
    assert _verify_refreshed(refreshed_path)["bundle_id"] == refreshed["bundle_id"]

    tampered = json.loads(
        (refreshed_path / "manifest.json").read_text(encoding="utf-8")
    )
    tampered["qsi_source_revision"]["accepted_predecessor"]["returns_sha256"] = "0" * 64
    tampered.pop("bundle_id")
    tampered["bundle_id"] = history.hashlib.sha256(
        history.canonical_json_bytes(tampered)
    ).hexdigest()
    tampered_path = tmp_path / "tampered-manifest.json"
    tampered_path.write_bytes(history.canonical_json_bytes(tampered))
    with pytest.raises(history.StrategyHistoryError, match="QSI refresh predecessor"):
        _verify_refreshed(refreshed_path, manifest=tampered_path)


@pytest.mark.parametrize(
    "mutation",
    [
        "qsi_return",
        "other_return",
        "stale_version",
        "post_live",
        "post_cutoff",
        "definition",
        "revision_qc",
        "seed",
        "missing_archive",
        "original_price",
    ],
)
def test_qsi_refresh_rejects_rehashed_forgery(tmp_path: Path, mutation: str) -> None:
    inputs = _bundle_inputs(tmp_path)
    seed = Path(
        history.write_bundle(
            tmp_path / "seed",
            **inputs,
            as_of_date="2026-09-17",
            live_inceptions={"QSI": "2026-01-05"},
        )["destination"]
    )
    current = tmp_path / "current.zip"
    extension = tmp_path / "extension.json"
    _qsi_current_archive(current, revised=True)
    _qsi_price_extension(extension, inputs["qsi_price_root"])
    refreshed = Path(
        history.write_qsi_refresh_bundle(
            tmp_path / "refresh",
            retained_manifest_path=seed / "manifest.json",
            retained_returns_path=seed / "returns.csv",
            qsi_subscription_archive=inputs["qsi_subscription_archive"],
            qsi_current_subscription_archive=current,
            qsi_appendix_workbook=inputs["qsi_appendix_workbook"],
            qsi_price_root=inputs["qsi_price_root"],
            price_extension_json=extension,
            as_of_date="2026-09-17",
        )["destination"]
    )
    manifest = json.loads((refreshed / "manifest.json").read_bytes())
    rows = list(
        history.csv.DictReader((refreshed / "returns.csv").read_text().splitlines())
    )
    qsi = next(row for row in rows if row["series_id"] == "QSI")
    receipt = manifest["qsi_source_revision"]
    if mutation == "qsi_return":
        qsi["return"] = "0.25"
    elif mutation == "other_return":
        next(row for row in rows if row["series_id"] != "QSI")["return"] = "0.25"
    elif mutation == "stale_version":
        qsi["strategy_version"] = receipt["accepted_predecessor"][
            "accepted_strategy_version"
        ]
    elif mutation in {"post_live", "post_cutoff"}:
        qsi["date"] = "2026-01-05" if mutation == "post_live" else "2026-09-18"
    elif mutation == "definition":
        next(row for row in manifest["series"] if row["series_id"] != "QSI")[
            "method"
        ] = "FORGED"
    elif mutation == "revision_qc":
        receipt["daily_reconstruction_validation"]["price_shape_mae"] = 0
    elif mutation == "seed":
        receipt["accepted_predecessor"]["manifest_path"] = str(
            tmp_path / "missing-seed.json"
        )
    elif mutation == "missing_archive":
        current.rename(tmp_path / "removed-current.zip")
    elif mutation == "original_price":
        price = inputs["qsi_price_root"] / "SPXL.csv"
        price.write_bytes(price.read_bytes() + b"\n")
        source = next(
            item
            for item in receipt["sources"]
            if item["source_id"] == "qsi-price-history-spxl"
        )
        source["sha256"], source["size_bytes"] = history._sha256(price)
    output = io.StringIO(newline="")
    writer = history.csv.DictWriter(
        output, fieldnames=history.RETURN_FIELDS, lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(rows)
    content = output.getvalue().encode()
    manifest["returns_artifact"].update(
        sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content)
    )
    manifest.pop("bundle_id")
    manifest["bundle_id"] = hashlib.sha256(
        history.canonical_json_bytes(manifest)
    ).hexdigest()
    with pytest.raises(history.StrategyHistoryError):
        _verify_refreshed(
            refreshed,
            manifest=history.canonical_json_bytes(manifest),
            returns=content,
        )


def test_qsi_refresh_cli_does_not_require_unrelated_sources(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inputs = _bundle_inputs(tmp_path)
    seed = Path(
        history.write_bundle(
            tmp_path / "seed",
            **inputs,
            as_of_date="2026-09-17",
            live_inceptions={"QSI": "2026-01-05"},
        )["destination"]
    )
    current = tmp_path / "current.zip"
    extension = tmp_path / "extension.json"
    _qsi_current_archive(current, revised=True)
    _qsi_price_extension(extension, inputs["qsi_price_root"])
    arguments = {
        "qsi-refresh-retained-manifest": seed / "manifest.json",
        "qsi-refresh-retained-returns": seed / "returns.csv",
        "qsi-subscription-archive": inputs["qsi_subscription_archive"],
        "qsi-current-subscription-archive": current,
        "qsi-appendix-workbook": inputs["qsi_appendix_workbook"],
        "qsi-price-root": inputs["qsi_price_root"],
        "price-extension-json": extension,
        "output-root": tmp_path / "output",
        "as-of-date": "2026-09-17",
    }
    assert (
        history.main(
            [
                part
                for key, value in arguments.items()
                for part in (f"--{key}", str(value))
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert (
        _verify_refreshed(Path(result["destination"]))["bundle_id"]
        == result["bundle_id"]
    )


def test_each_series_is_capped_at_its_own_live_inception(tmp_path: Path) -> None:
    """Prehistory is admitted per strategy, not against one global boundary.

    `portfolio_target_series` rejects a series whose last row reaches that
    strategy's own account-live start, so capping every series at a single
    as-of discards evidence that is still admissible for the later-starting
    strategies. A name that is not in this bundle is recorded, not fatal: the
    caller supplies the whole product's inception map.
    """
    tt_path = tmp_path / "tt.xlsx"
    _tt(tt_path)
    uncapped, definition = history._tt(tt_path)
    last = date.fromisoformat(max(row["date"] for row in uncapped))
    boundary = last - timedelta(days=3)

    returns, manifest = history.build_bundle(
        **_bundle_inputs(tmp_path),
        as_of_date="2026-08-03",
        live_inceptions={
            definition["series_id"]: boundary.isoformat(),
            "Series That Is Not In This Bundle": "2020-01-01",
        },
    )
    payload = json.loads(manifest)
    assert payload["live_inceptions_applied"] == {
        definition["series_id"]: boundary.isoformat()
    }
    assert payload["live_inceptions_not_in_bundle"] == [
        "Series That Is Not In This Bundle"
    ]
    capped = [
        row
        for row in history.csv.DictReader(io.StringIO(returns.decode("utf-8")))
        if row["series_id"] == definition["series_id"]
    ]
    assert capped
    assert max(date.fromisoformat(row["date"]) for row in capped) < boundary
    entry = next(
        item
        for item in payload["series"]
        if item["series_id"] == definition["series_id"]
    )
    assert entry["live_inception"] == boundary.isoformat()
    assert entry["return_observations"] == len(capped)
    assert entry["observed_end"] == capped[-1]["date"]
    assert entry["source_rows_excluded_at_or_after_live_inception"] > 0
    assert entry["coverage_disposition"] == (
        "COMPLETE_STRICTLY_BEFORE_ACCOUNT_LIVE_INCEPTION"
    )


def test_readers_do_not_admit_rows_after_the_as_of_date(tmp_path: Path) -> None:
    """Both readers used to emit rows the bundle's own guard then rejected.

    The TT sheet is a live API export that runs to the pull date, and the QSI
    appendix carries weeks past the declared boundary. Neither was truncated on
    the path this build uses, so `build_bundle` failed with "history contains
    observations after as_of_date" and no bundle could be produced at all.
    """
    tt_path = tmp_path / "tt.xlsx"
    _tt(tt_path)
    uncapped, _definition = history._tt(tt_path)
    # The reader still requires a substantial history, so trim only a little.
    boundary = date.fromisoformat(max(row["date"] for row in uncapped)) - timedelta(
        days=2
    )
    capped, _definition = history._tt(tt_path, as_of_date=boundary)
    assert capped
    assert len(capped) < len(uncapped)
    assert max(date.fromisoformat(row["date"]) for row in capped) <= boundary

    archive = tmp_path / "qsi.zip"
    appendix = tmp_path / "qsi.xlsx"
    prices = tmp_path / "qsi-prices"
    _qsi_subscription_archive(archive)
    _qsi_appendix(appendix)
    _qsi_prices(prices)
    qsi_uncapped, _definition = history._qsi(archive, appendix, prices)
    qsi_boundary = date.fromisoformat(
        max(row["date"] for row in qsi_uncapped)
    ) - timedelta(days=14)
    qsi_capped, _definition = history._qsi(
        archive, appendix, prices, as_of_date=qsi_boundary
    )
    assert qsi_capped
    assert len(qsi_capped) < len(qsi_uncapped)
    assert max(date.fromisoformat(row["date"]) for row in qsi_capped) <= qsi_boundary


def test_grizzly_manual_live_file_is_validated_as_combined_subset(
    tmp_path: Path,
) -> None:
    blended = tmp_path / "grizzly-all.csv"
    live = tmp_path / "grizzly-live.csv"
    header = "Date (ET),Action,SPX,Prev Price,Profit / Loss,PnL %,Model,Buy & Hold\n"
    start = datetime(2020, 1, 2, 15)
    combined_rows = []
    for index in range(102):
        action = "Sell" if index % 2 == 0 else "Rebuy"
        observed = start + timedelta(days=index)
        pnl = "1" if action == "Sell" else ""
        combined_rows.append(
            f"{observed:%Y-%m-%d %H:%M} ET,{action},100,99,1,{pnl},100,100\n"
        )
    blended.write_text(header + "".join(combined_rows), encoding="utf-8")
    initialization = "2020-01-01 15:00 ET,Buy,100,99,1,,100,100\n"
    live.write_text(header + initialization + "".join(combined_rows), encoding="utf-8")

    rows, validation, sources = history._grizzly_manual_histories(blended, live)

    assert len(rows) == 102
    assert validation["exact_live_overlap_observations"] == 102
    assert validation["live_initialization_rows_not_repeated_in_all_history"] == 1
    assert validation["realized_model_return_observations"] == 51
    assert validation["status"] == "CONSISTENT_EXCEPT_LIVE_INITIALIZATION_ROW"
    assert {item["source_id"] for item in sources} == {
        "grizzlybulls-all-backtest-live-trade-history",
        "grizzlybulls-live-only-trade-history",
    }


def _eu_curve(start, days, *, step="0.01"):
    """A provider equity curve: one continuous level path, no layer marker."""

    level = history.Decimal("100000")
    ordered = []
    for index in range(days):
        if index:
            level *= history.Decimal(1) + history.Decimal(step)
        ordered.append((start + timedelta(days=index), (level, history.Decimal(0))))
    return ordered


EU_ARTIFACT = {"sha256": "a" * 64, "size_bytes": 4096}


def _eu_backtest(ordered):
    return history._p123_eu_backtest(
        ordered,
        generation_id="b" * 64,
        exact_ids={"1764562", "1897754"},
        strategy_name="EU multifactor microcap model",
        equity_artifact=EU_ARTIFACT,
    )


def test_eu_prehistory_stops_strictly_before_the_provider_launch() -> None:
    launch = history.P123_EU_PROVIDER_LAUNCH
    ordered = _eu_curve(launch - timedelta(days=5), 11)

    rows, definition = _eu_backtest(ordered)

    assert definition["series_id"] == "EU [P123]"
    assert definition["provider_launch"] == launch.isoformat()
    # Five observations before the launch yield four returns, and the last one
    # lands the day before it: the launch day itself is live, never prehistory.
    assert definition["observed_end"] == (launch - timedelta(days=1)).isoformat()
    assert definition["return_observations"] == 4
    assert definition["source_rows_excluded_at_or_after_provider_launch"] == 6
    assert {row["evidence_layer"] for row in rows} == {"BACKTEST"}
    assert all(row["return"] == "0.01" for row in rows)
    assert {row["strategy_version"] for row in rows} == {definition["strategy_version"]}
    assert definition["source_artifacts"][0]["sha256"] == EU_ARTIFACT["sha256"]


def test_eu_prehistory_is_absent_when_the_capture_starts_after_the_launch() -> None:
    """The subscribed copy's curve begins when the copy was created."""

    ordered = _eu_curve(history.P123_EU_PROVIDER_LAUNCH + timedelta(days=30), 40)

    assert _eu_backtest(ordered) is None


def test_a_launch_on_a_non_trading_day_admits_only_earlier_sessions() -> None:
    launch = history.P123_EU_PROVIDER_LAUNCH
    ordered = [
        item for item in _eu_curve(launch - timedelta(days=4), 9) if item[0] != launch
    ]

    rows, definition = _eu_backtest(ordered)

    assert definition["observed_end"] < launch.isoformat()
    assert all(row["date"] < launch.isoformat() for row in rows)


def test_eu_prehistory_needs_two_observations_to_form_a_return() -> None:
    assert (
        _eu_backtest(_eu_curve(history.P123_EU_PROVIDER_LAUNCH - timedelta(days=1), 5))
        is None
    )


DESIGNER_VERSION = "p123-eu-connected-model:" + "c" * 64


def _designer_generation(root: Path, rows: list[tuple[str, str, str]]) -> Path:
    """A staged designer-model generation: returns bound by a manifest digest."""

    body = "series_id,date,return,evidence_layer,return_basis\n" + "".join(
        "EU multifactor microcap model,%s,%s,%s,"
        "PROVIDER_PUBLISHED_MODEL_EQUITY_CURVE\n" % row
        for row in rows
    )
    payload = body.encode("utf-8")
    generation_id = "d" * 64
    generation = root / generation_id
    generation.mkdir(parents=True)
    (generation / "returns.csv").write_bytes(payload)
    (generation / "generation.json").write_text(
        json.dumps(
            {
                "generation_id": generation_id,
                "verification": "VERIFIED",
                "artifacts": [
                    {
                        "artifact_id": "returns.csv",
                        "sha256": hashlib.sha256(payload).hexdigest(),
                        "size_bytes": len(payload),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (generation / "catalog.json").write_text(
        json.dumps(
            {
                "series": {
                    "currency": "EUR",
                    "provider_launch": "2024-02-18",
                    "provider_revision_dates": ["2025-09-06"],
                }
            }
        ),
        encoding="utf-8",
    )
    return generation


def test_designer_curve_admits_the_post_launch_rows_as_model_live(
    tmp_path: Path,
) -> None:
    """Kill test: the EU designer curve is MODEL_LIVE after launch, never backtest."""

    generation = _designer_generation(
        tmp_path,
        [
            ("2024-02-15", "0.01", "BACKTEST"),
            ("2024-02-16", "0.02", "BACKTEST"),
            ("2024-02-19", "0.03", "PROVIDER_MODEL_LIVE"),
            ("2024-02-20", "0.04", "PROVIDER_MODEL_LIVE"),
        ],
    )

    rows, definition = history._p123_eu_designer_curve(generation, DESIGNER_VERSION)

    assert [(row["date"], row["evidence_layer"]) for row in rows] == [
        ("2024-02-15", "BACKTEST"),
        ("2024-02-16", "BACKTEST"),
        ("2024-02-19", "MODEL_LIVE"),
        ("2024-02-20", "MODEL_LIVE"),
    ]
    assert {row["series_id"] for row in rows} == {"EU [P123]"}
    # The definition still describes the BACKTEST rows, so prehistory consumers
    # read what they always did; the live layer is counted beside it.
    assert definition["return_observations"] == 2
    assert definition["observed_end"] == "2024-02-16"
    assert definition["model_live_observations"] == 2
    assert (definition["model_live_start"], definition["model_live_end"]) == (
        "2024-02-19",
        "2024-02-20",
    )
    assert definition["provider_launch"] == "2024-02-18"
    assert definition["strategy_version"] == DESIGNER_VERSION


def test_bundle_keeps_eu_model_live_past_the_account_live_boundary(
    tmp_path: Path,
) -> None:
    """The account-live boundary cuts backtest rows only; model live runs on."""

    inputs = _bundle_inputs(tmp_path)
    generation = _designer_generation(
        tmp_path / "designer",
        [
            ("2024-02-15", "0.01", "BACKTEST"),
            ("2024-02-16", "0.02", "BACKTEST"),
            ("2024-02-19", "0.03", "PROVIDER_MODEL_LIVE"),
            ("2025-12-01", "0.04", "PROVIDER_MODEL_LIVE"),
        ],
    )
    result = history.write_bundle(
        tmp_path / "bundle",
        **inputs,
        p123_eu_designer_model_generation=generation,
        p123_eu_strategy_version=DESIGNER_VERSION,
        as_of_date="2026-09-17",
        live_inceptions={"EU [P123]": "2025-11-21"},
    )
    returns = (Path(str(result["destination"])) / "returns.csv").read_text(
        encoding="utf-8"
    )
    eu = [
        line.split(",")
        for line in returns.splitlines()[1:]
        if line.startswith("EU [P123],")
    ]
    assert [(row[1], row[3]) for row in eu] == [
        ("2024-02-15", "BACKTEST"),
        ("2024-02-16", "BACKTEST"),
        ("2024-02-19", "MODEL_LIVE"),
        ("2025-12-01", "MODEL_LIVE"),
    ]


def test_designer_curve_refuses_model_live_that_overlaps_the_backtest(
    tmp_path: Path,
) -> None:
    generation = _designer_generation(
        tmp_path,
        [
            ("2024-02-15", "0.01", "BACKTEST"),
            ("2024-02-16", "0.02", "BACKTEST"),
            ("2024-02-16", "0.03", "PROVIDER_MODEL_LIVE"),
        ],
    )

    with pytest.raises(history.StrategyHistoryError, match="overlaps the backtest"):
        history._p123_eu_designer_curve(generation, DESIGNER_VERSION)


def test_designer_curve_refuses_model_live_before_the_provider_launch(
    tmp_path: Path,
) -> None:
    """A row between the backtest's end and the launch belongs to neither layer."""

    generation = _designer_generation(
        tmp_path,
        [
            ("2024-02-15", "0.01", "BACKTEST"),
            ("2024-02-16", "0.02", "BACKTEST"),
            ("2024-02-17", "0.03", "PROVIDER_MODEL_LIVE"),
        ],
    )

    with pytest.raises(history.StrategyHistoryError, match="precedes the provider"):
        history._p123_eu_designer_curve(generation, DESIGNER_VERSION)


def test_designer_curve_labels_each_layer_and_the_bundle_keeps_the_live_label(
    tmp_path: Path,
) -> None:
    """The series label is the backtest's; the model-live rows carry their own label."""

    rows = [
        ("2024-02-15", "0.01", "BACKTEST"),
        ("2024-02-16", "0.02", "BACKTEST"),
        ("2024-02-19", "0.03", "PROVIDER_MODEL_LIVE"),
        ("2025-12-01", "0.04", "PROVIDER_MODEL_LIVE"),
    ]
    _rows, definition = history._p123_eu_designer_curve(
        _designer_generation(tmp_path / "curve", rows), DESIGNER_VERSION
    )
    [series_label] = definition["series_labels"]
    assert series_label["layer"] == "BACKTEST"
    assert series_label["window"] == {
        "first": "2024-02-15",
        "last": "2024-02-16",
        "observations": 2,
    }
    [live_label] = definition["segment_labels"]
    assert live_label["layer"] == "MODEL_LIVE"
    assert live_label["window"] == {
        "first": "2024-02-19",
        "last": "2025-12-01",
        "observations": 2,
    }

    # After the account-live cap the backtest label is refit and the live one stays.
    inputs = _bundle_inputs(tmp_path)
    result = history.write_bundle(
        tmp_path / "bundle",
        **inputs,
        p123_eu_designer_model_generation=_designer_generation(
            tmp_path / "designer", rows
        ),
        p123_eu_strategy_version=DESIGNER_VERSION,
        as_of_date="2026-09-17",
        live_inceptions={"EU [P123]": "2025-11-21"},
    )
    manifest = json.loads(
        (Path(str(result["destination"])) / "manifest.json").read_text(encoding="utf-8")
    )
    eu = next(item for item in manifest["series"] if item["series_id"] == "EU [P123]")
    assert eu["series_labels"][0]["layer"] == "BACKTEST"
    assert [item["layer"] for item in eu["segment_labels"]] == ["MODEL_LIVE"]


def test_designer_curve_carries_the_currency_and_revision_dates(
    tmp_path: Path,
) -> None:
    """The model publishes in EUR while the owner holds it in a USD account."""

    generation = _designer_generation(
        tmp_path,
        [("2024-02-15", "0.01", "BACKTEST"), ("2024-02-16", "0.02", "BACKTEST")],
    )

    _rows, definition = history._p123_eu_designer_curve(generation, DESIGNER_VERSION)

    assert definition["provider_currency"] == "EUR"
    assert definition["provider_revision_dates"] == ["2025-09-06"]
    assert definition["implementation_reconciliation_status"] == (
        "MODEL_TO_ACCOUNT_RECONCILIATION_RETAINED_SEPARATELY"
    )


def test_designer_curve_refuses_returns_that_differ_from_the_manifest(
    tmp_path: Path,
) -> None:
    generation = _designer_generation(
        tmp_path,
        [("2024-02-15", "0.01", "BACKTEST"), ("2024-02-16", "0.02", "BACKTEST")],
    )
    (generation / "returns.csv").write_text("series_id,date\n", encoding="utf-8")

    with pytest.raises(
        history.StrategyHistoryError, match="differ from the generation"
    ):
        history._p123_eu_designer_curve(generation, DESIGNER_VERSION)


def test_designer_curve_refuses_an_unverified_generation(tmp_path: Path) -> None:
    generation = _designer_generation(
        tmp_path,
        [("2024-02-15", "0.01", "BACKTEST"), ("2024-02-16", "0.02", "BACKTEST")],
    )
    manifest = json.loads((generation / "generation.json").read_text(encoding="utf-8"))
    manifest["verification"] = "UNVERIFIED"
    (generation / "generation.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(history.StrategyHistoryError, match="not verified"):
        history._p123_eu_designer_curve(generation, DESIGNER_VERSION)


def test_designer_curve_refuses_prehistory_that_reaches_the_launch(
    tmp_path: Path,
) -> None:
    """A row on the launch day is live evidence, so admitting it would relabel."""

    generation = _designer_generation(
        tmp_path,
        [("2024-02-16", "0.01", "BACKTEST"), ("2024-02-18", "0.02", "BACKTEST")],
    )

    with pytest.raises(
        history.StrategyHistoryError, match="reaches the provider launch"
    ):
        history._p123_eu_designer_curve(generation, DESIGNER_VERSION)


def test_designer_curve_refuses_an_unexpected_evidence_layer(tmp_path: Path) -> None:
    generation = _designer_generation(
        tmp_path,
        [("2024-02-15", "0.01", "BACKTEST"), ("2024-02-16", "0.02", "ACCOUNT_LIVE")],
    )

    with pytest.raises(history.StrategyHistoryError, match="unexpected evidence layer"):
        history._p123_eu_designer_curve(generation, DESIGNER_VERSION)


def _refresh_for_sidecar(root: Path) -> tuple[dict[str, object], Path, dict[str, Any]]:
    inputs = _bundle_inputs(root)
    current = root / "qsi-current.zip"
    extension = root / "qsi-extension.json"
    _qsi_current_archive(current, revised=True)
    _qsi_price_extension(extension, inputs["qsi_price_root"])
    retained = history.write_bundle(
        root / "retained",
        **inputs,
        as_of_date="2026-09-17",
        live_inceptions={"QSI": "2026-01-05"},
    )
    retained_path = Path(str(retained["destination"]))
    refreshed = history.write_qsi_refresh_bundle(
        root / "refreshed",
        retained_manifest_path=retained_path / "manifest.json",
        retained_returns_path=retained_path / "returns.csv",
        qsi_subscription_archive=inputs["qsi_subscription_archive"],
        qsi_current_subscription_archive=current,
        qsi_appendix_workbook=inputs["qsi_appendix_workbook"],
        qsi_price_root=inputs["qsi_price_root"],
        price_extension_json=extension,
        as_of_date="2026-09-17",
    )
    return refreshed, Path(str(refreshed["destination"])), inputs


def test_qsi_refresh_refuses_an_archive_that_ends_before_the_cutoff(
    tmp_path: Path,
) -> None:
    _, bundle_root, inputs = _refresh_for_sidecar(tmp_path)
    sidecar = json.loads((bundle_root / "sources.local.json").read_bytes())
    with pytest.raises(history.StrategyHistoryError, match="use the newer archive"):
        history.write_qsi_refresh_bundle(
            tmp_path / "stale",
            retained_manifest_path=Path(
                sidecar["accepted_predecessor"]["manifest_path"]
            ),
            retained_returns_path=Path(sidecar["accepted_predecessor"]["returns_path"]),
            qsi_subscription_archive=inputs["qsi_subscription_archive"],
            qsi_current_subscription_archive=Path(
                sidecar["sources"]["qsi-current-paid-subscription-archive"]
            ),
            qsi_appendix_workbook=inputs["qsi_appendix_workbook"],
            qsi_price_root=inputs["qsi_price_root"],
            price_extension_json=Path(sidecar["sources"]["qsi-yahoo-price-extension"]),
            as_of_date="2026-12-18",
        )


def test_the_qsi_sources_sidecar_binds_each_locator_to_its_hash(
    tmp_path: Path,
) -> None:
    """#907: a replaced source is refused by name before the re-derive starts."""

    _, bundle_root, inputs = _refresh_for_sidecar(tmp_path)
    manifest = json.loads((bundle_root / "manifest.json").read_bytes())
    sidecar_path = bundle_root / "sources.local.json"
    sources, _seed_manifest, _seed_returns = history.load_qsi_sources_sidecar(
        sidecar_path, manifest["bundle_id"]
    )
    assert sources
    with pytest.raises(history.StrategyHistoryError, match="another bundle"):
        history.load_qsi_sources_sidecar(sidecar_path, "0" * 64)
    victim = inputs["qsi_subscription_archive"]
    victim.write_bytes(victim.read_bytes() + b"x")
    with pytest.raises(history.StrategyHistoryError, match="changed since"):
        history.load_qsi_sources_sidecar(sidecar_path, manifest["bundle_id"])


def test_a_qsi_source_under_scratch_is_refused_at_write_and_at_read(
    tmp_path: Path,
) -> None:
    """Kill test (#907): a scratch cleanup between S3 and the last re-derive."""

    scratch = tmp_path / "scratch" / "run"
    scratch.mkdir(parents=True)
    with pytest.raises(history.StrategyHistoryError, match="not scratch"):
        _refresh_for_sidecar(scratch)
    durable = tmp_path / "durable"
    durable.mkdir()
    _, bundle_root, _ = _refresh_for_sidecar(durable)
    manifest = json.loads((bundle_root / "manifest.json").read_bytes())
    sidecar_path = bundle_root / "sources.local.json"
    sidecar = json.loads(sidecar_path.read_bytes())
    key = sorted(sidecar["sources"])[0]
    moved = tmp_path / "scratch" / "moved.bin"
    moved.write_bytes(Path(sidecar["sources"][key]).read_bytes())
    sidecar["sources"][key] = str(moved)
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    with pytest.raises(history.StrategyHistoryError, match="not scratch"):
        history.load_qsi_sources_sidecar(sidecar_path, manifest["bundle_id"])


def test_a_junction_into_scratch_is_refused_even_though_its_path_looks_durable(
    tmp_path: Path,
) -> None:
    """Review of #907: the scratch check follows the locator to where it points."""

    import os

    real = tmp_path / "scratch" / "inputs"
    real.mkdir(parents=True)
    link = tmp_path / "durable-inputs"
    try:
        os.symlink(real, link, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            pytest.skip("cannot create a directory link here")
        # a junction needs no privilege on Windows
        made = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(real)],
            capture_output=True,
            check=False,
        )
        if made.returncode != 0:
            pytest.skip("cannot create a junction here")
    with pytest.raises(history.StrategyHistoryError, match="not scratch"):
        history._refuse_scratch_locator(link / "archive.zip")


def test_a_rehearsal_may_read_its_own_run_folder_but_no_other_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = tmp_path / "scratch" / "run"
    monkeypatch.setenv("QE_WRITE_ONLY_UNDER", str(run))
    history._refuse_scratch_locator(run / "downloads" / "a.zip")
    with pytest.raises(history.StrategyHistoryError, match="not scratch"):
        history._refuse_scratch_locator(tmp_path / "scratch" / "other" / "a.zip")


# --- three-layer rows in a retained bundle (train 2, R2) -----------------------


def _layered_seed(
    tmp_path: Path, layer: str, *, declare: bool
) -> tuple[bytes, bytes, str]:
    """A rehashed copy of the seed with one extra row of ``layer`` on a non-QSI series."""

    inputs = _bundle_inputs(tmp_path)
    seed = Path(
        history.write_bundle(
            tmp_path / "seed",
            **inputs,
            as_of_date="2026-09-17",
            live_inceptions={"QSI": "2026-01-05"},
        )["destination"]
    )
    manifest = json.loads((seed / "manifest.json").read_bytes())
    rows = list(history.csv.DictReader((seed / "returns.csv").read_text().splitlines()))
    definition = next(item for item in manifest["series"] if item["series_id"] != "QSI")
    series_id = definition["series_id"]
    extra = {
        "series_id": series_id,
        "date": "2026-09-17",
        "return": "0.01",
        "evidence_layer": layer,
        "strategy_version": definition["strategy_version"],
    }
    rows.append(extra)
    rows.sort(key=lambda row: (row["series_id"], row["date"]))
    if declare:
        from series_label import SeriesLabel

        definition["segment_labels"] = [
            SeriesLabel(
                layer="MODEL_LIVE",
                entity_id="designer model",
                entity_role="DESIGNER_MODEL",
                first="2026-09-17",
                last="2026-09-17",
                observations=1,
                currency="USD",
                return_basis="PROVIDER_PUBLISHED_MODEL_EQUITY_CURVE_LEVEL_RATIO",
                cost_basis="NET",
            ).to_dict()
        ]
    output = io.StringIO(newline="")
    writer = history.csv.DictWriter(
        output, fieldnames=history.RETURN_FIELDS, lineterminator="\n"
    )
    writer.writeheader()
    writer.writerows(rows)
    content = output.getvalue().encode()
    manifest["returns_artifact"].update(
        sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content)
    )
    manifest.pop("bundle_id")
    manifest["bundle_id"] = hashlib.sha256(
        history.canonical_json_bytes(manifest)
    ).hexdigest()
    return history.canonical_json_bytes(manifest), content, series_id


def test_a_retained_bundle_admits_a_declared_model_live_layer(tmp_path: Path) -> None:
    manifest, content, series_id = _layered_seed(tmp_path, "MODEL_LIVE", declare=True)
    _, rows = history._validated_retained_bundle(manifest, content)
    assert any(
        row["series_id"] == series_id and row["evidence_layer"] == "MODEL_LIVE"
        for row in rows
    )


@pytest.mark.parametrize(
    ("layer", "declare"),
    [
        ("ACCOUNT_LIVE", False),
        ("COPY_RECORD", False),
        ("PROVIDER_LIVE", False),
        ("MODEL_LIVE", False),  # a model-live row nothing declares
    ],
)
def test_a_retained_bundle_refuses_every_other_layer(
    tmp_path: Path, layer: str, declare: bool
) -> None:
    manifest, content, _ = _layered_seed(tmp_path, layer, declare=declare)
    with pytest.raises(history.StrategyHistoryError, match="retained layers differ"):
        history._validated_retained_bundle(manifest, content)


_EU_BACKTEST = [
    ("2024-02-15", "0.01", "BACKTEST"),
    ("2024-02-16", "0.02", "BACKTEST"),
]
_EU_LIVE = [
    ("2024-02-19", "0.03", "PROVIDER_MODEL_LIVE"),
    ("2024-02-20", "0.04", "PROVIDER_MODEL_LIVE"),
]


def _eu_seed(tmp_path: Path) -> Path:
    inputs = _bundle_inputs(tmp_path)
    seed = history.write_bundle(
        tmp_path / "seed",
        **inputs,
        p123_eu_designer_model_generation=_designer_generation(
            tmp_path / "designer-seed", _EU_BACKTEST
        ),
        p123_eu_strategy_version=DESIGNER_VERSION,
        as_of_date="2026-09-17",
        live_inceptions={"QSI": "2026-01-05"},
    )
    return Path(str(seed["destination"]))


def _eu_refresh(
    tmp_path: Path, seed: Path, rows: list[tuple[str, str, str]], as_of: str
) -> dict[str, object]:
    return history.write_eu_model_live_refresh_bundle(
        tmp_path / "refreshed",
        retained_manifest_path=seed / "manifest.json",
        retained_returns_path=seed / "returns.csv",
        designer_model_generation=_designer_generation(tmp_path / "designer-new", rows),
        as_of_date=as_of,
    )


def test_eu_refresh_adds_only_the_model_live_layer_to_the_seed(
    tmp_path: Path,
) -> None:
    """Kill test: every seed row stays byte for byte; only EU MODEL_LIVE is added."""

    seed = _eu_seed(tmp_path)
    result = _eu_refresh(tmp_path, seed, [*_EU_BACKTEST, *_EU_LIVE], "2026-11-06")
    refreshed = Path(str(result["destination"]))
    seed_lines = (seed / "returns.csv").read_text(encoding="utf-8").splitlines()
    new_lines = (refreshed / "returns.csv").read_text(encoding="utf-8").splitlines()
    added = [line for line in new_lines if line not in set(seed_lines)]
    assert [line.split(",")[:2] for line in added] == [
        ["EU [P123]", "2024-02-19"],
        ["EU [P123]", "2024-02-20"],
    ]
    assert all(line.split(",")[3] == "MODEL_LIVE" for line in added)
    assert [line for line in new_lines if line not in added] == seed_lines
    manifest = json.loads((refreshed / "manifest.json").read_text(encoding="utf-8"))
    eu = next(item for item in manifest["series"] if item["series_id"] == "EU [P123]")
    assert eu["model_live_observations"] == 2
    assert eu["return_observations"] == len(_EU_BACKTEST)
    assert manifest["eu_model_live_refresh"]["model_live_last"] == "2024-02-20"
    assert manifest["as_of_date"] == "2026-11-06"


def test_eu_refresh_refuses_to_move_the_seed_backtest(tmp_path: Path) -> None:
    seed = _eu_seed(tmp_path)
    moved = [("2024-02-15", "0.011", "BACKTEST"), _EU_BACKTEST[1], *_EU_LIVE]
    with pytest.raises(history.StrategyHistoryError, match="BACKTEST rows"):
        _eu_refresh(tmp_path, seed, moved, "2026-11-06")


def test_eu_refresh_refuses_a_designer_curve_without_live_rows(
    tmp_path: Path,
) -> None:
    seed = _eu_seed(tmp_path)
    with pytest.raises(history.StrategyHistoryError, match="no live rows"):
        _eu_refresh(tmp_path, seed, _EU_BACKTEST, "2026-11-06")


def test_eu_refresh_refuses_live_rows_past_the_as_of_date(tmp_path: Path) -> None:
    seed = _eu_seed(tmp_path)
    with pytest.raises(history.StrategyHistoryError, match="pass the as-of"):
        _eu_refresh(tmp_path, seed, [*_EU_BACKTEST, *_EU_LIVE], "2024-02-19")


def test_eu_refresh_refuses_a_seed_that_already_has_live_rows(tmp_path: Path) -> None:
    seed = _eu_seed(tmp_path)
    first = _eu_refresh(tmp_path, seed, [*_EU_BACKTEST, *_EU_LIVE], "2026-11-06")
    again = tmp_path / "again"
    with pytest.raises(history.StrategyHistoryError, match="already carries"):
        history.write_eu_model_live_refresh_bundle(
            again,
            retained_manifest_path=Path(str(first["destination"])) / "manifest.json",
            retained_returns_path=Path(str(first["destination"])) / "returns.csv",
            designer_model_generation=_designer_generation(
                tmp_path / "designer-again", [*_EU_BACKTEST, *_EU_LIVE]
            ),
            as_of_date="2026-11-06",
        )


_EU_LIVE_NEWER = [
    *_EU_LIVE,
    ("2024-02-21", "0.05", "PROVIDER_MODEL_LIVE"),
    ("2024-02-22", "0.06", "PROVIDER_MODEL_LIVE"),
]


def _qsi_eu_setup(tmp_path: Path) -> dict[str, Any]:
    """A seed that already carries EU model-live rows, plus the QSI refresh inputs."""

    inputs = _bundle_inputs(tmp_path)
    seed = Path(
        str(
            history.write_bundle(
                tmp_path / "seed",
                **inputs,
                p123_eu_designer_model_generation=_designer_generation(
                    tmp_path / "designer-seed", _EU_BACKTEST
                ),
                p123_eu_strategy_version=DESIGNER_VERSION,
                as_of_date="2026-09-17",
                live_inceptions={"QSI": "2026-01-05"},
            )["destination"]
        )
    )
    first = _eu_refresh(tmp_path, seed, [*_EU_BACKTEST, *_EU_LIVE], "2026-09-17")
    current = tmp_path / "qsi-current.zip"
    extension = tmp_path / "qsi-extension.json"
    _qsi_current_archive(current, revised=True)
    _qsi_price_extension(extension, inputs["qsi_price_root"])
    retained = Path(str(first["destination"]))
    return {
        "retained_manifest_path": retained / "manifest.json",
        "retained_returns_path": retained / "returns.csv",
        "qsi_subscription_archive": inputs["qsi_subscription_archive"],
        "qsi_current_subscription_archive": current,
        "qsi_appendix_workbook": inputs["qsi_appendix_workbook"],
        "qsi_price_root": inputs["qsi_price_root"],
        "price_extension_json": extension,
        "as_of_date": "2026-09-17",
    }


def _qsi_eu_refresh(
    tmp_path: Path, setup: dict[str, Any], rows: list[tuple[str, str, str]]
) -> dict[str, object]:
    return history.write_qsi_refresh_bundle(
        tmp_path / "combined",
        **setup,
        eu_designer_model_generation=_designer_generation(
            tmp_path / "designer-ext", rows
        ),
    )


def test_qsi_refresh_extends_eu_model_live_from_a_newer_designer_generation(
    tmp_path: Path,
) -> None:
    """Kill test: one build; the EU prefix is byte for byte, only newer rows append."""

    setup = _qsi_eu_setup(tmp_path)
    seed_lines = setup["retained_returns_path"].read_text(encoding="utf-8").splitlines()
    result = _qsi_eu_refresh(tmp_path, setup, [*_EU_BACKTEST, *_EU_LIVE_NEWER])
    combined = Path(str(result["destination"]))
    new_lines = (combined / "returns.csv").read_text(encoding="utf-8").splitlines()

    def eu(lines: list[str]) -> list[str]:
        return [line for line in lines if line.startswith("EU [P123],")]

    assert eu(new_lines)[: len(eu(seed_lines))] == eu(seed_lines)
    added = eu(new_lines)[len(eu(seed_lines)) :]
    assert [line.split(",")[:2] for line in added] == [
        ["EU [P123]", "2024-02-21"],
        ["EU [P123]", "2024-02-22"],
    ]
    assert all(line.split(",")[3] == "MODEL_LIVE" for line in added)
    manifest = json.loads((combined / "manifest.json").read_text(encoding="utf-8"))
    block = manifest["eu_model_live_refresh"]
    assert block["model_live_last"] == "2024-02-22"
    assert block["extends_model_live"] == {"observations": 2, "last": "2024-02-20"}
    assert "qsi_source_revision" in manifest
    eu_definition = next(
        item for item in manifest["series"] if item["series_id"] == "EU [P123]"
    )
    assert eu_definition["model_live_observations"] == 4
    assert eu_definition["model_live_start"] == "2024-02-19"
    assert eu_definition["model_live_end"] == "2024-02-22"
    designer_returns = (
        next(Path(str(result["destination"])).parent.parent.rglob("designer-ext"))
        / ("d" * 64)
        / "returns.csv"
    )
    assert (
        eu_definition["source_artifacts"][0]["sha256"]
        == hashlib.sha256(designer_returns.read_bytes()).hexdigest()
    )
    assert (
        eu_definition["source_artifacts"][0]["sha256"]
        != next(
            item
            for item in json.loads(
                setup["retained_manifest_path"].read_text(encoding="utf-8")
            )["series"]
            if item["series_id"] == "EU [P123]"
        )["source_artifacts"][0]["sha256"]
    )
    # the replay re-derives the whole bundle, EU extension included
    assert _verify_refreshed(combined)["bundle_id"] == result["bundle_id"]


def test_qsi_eu_extension_replay_rejects_a_changed_designer_source(
    tmp_path: Path,
) -> None:
    setup = _qsi_eu_setup(tmp_path)
    result = _qsi_eu_refresh(tmp_path, setup, [*_EU_BACKTEST, *_EU_LIVE_NEWER])
    sidecar = json.loads(
        (Path(str(result["destination"])) / "sources.local.json").read_bytes()
    )
    designer = Path(sidecar["sources"][history.EU_DESIGNER_RETURNS_SOURCE_ID])
    designer.write_bytes(designer.read_bytes() + b"\n")
    with pytest.raises(history.StrategyHistoryError):
        _verify_refreshed(Path(str(result["destination"])))


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (
            [
                ("2024-02-15", "0.011", "BACKTEST"),
                _EU_BACKTEST[1],
                *_EU_LIVE_NEWER,
            ],
            "BACKTEST rows",
        ),
        (
            [
                *_EU_BACKTEST,
                ("2024-02-19", "0.031", "PROVIDER_MODEL_LIVE"),
                *_EU_LIVE_NEWER[1:],
            ],
            "prefix must stay byte for byte",
        ),
        ([*_EU_BACKTEST, *_EU_LIVE], "not newer"),
        ([*_EU_BACKTEST, *_EU_LIVE_NEWER[:1]], "prefix must stay byte for byte"),
    ],
)
def test_qsi_eu_extension_refuses_a_designer_generation_that_is_not_a_pure_extension(
    tmp_path: Path, rows: list[tuple[str, str, str]], message: str
) -> None:
    setup = _qsi_eu_setup(tmp_path)
    with pytest.raises(history.StrategyHistoryError, match=message):
        _qsi_eu_refresh(tmp_path, setup, rows)


def test_qsi_eu_extension_refuses_live_rows_past_the_as_of_date(
    tmp_path: Path,
) -> None:
    setup = _qsi_eu_setup(tmp_path)
    # the seed was cut at 2026-09-17; rows dated after the new cutoff are refused
    setup["as_of_date"] = "2024-02-21"
    with pytest.raises(history.StrategyHistoryError, match="pass the as-of"):
        _qsi_eu_refresh(tmp_path, setup, [*_EU_BACKTEST, *_EU_LIVE_NEWER])


def test_eu_designer_arguments_alone_do_not_build_anything(tmp_path: Path) -> None:
    """The extension exists only inside a QSI refresh; a bare EU argument is a refusal."""

    designer = _designer_generation(tmp_path / "designer", _EU_BACKTEST + _EU_LIVE)
    with pytest.raises(SystemExit):
        history.main(
            [
                "--p123-eu-designer-model-generation",
                str(designer),
                "--qsi-subscription-archive",
                str(tmp_path / "x"),
                "--qsi-appendix-workbook",
                str(tmp_path / "x"),
                "--qsi-price-root",
                str(tmp_path),
                "--as-of-date",
                "2026-09-17",
                "--output-root",
                str(tmp_path / "out"),
            ]
        )
    assert not (tmp_path / "out").exists()


def test_qsi_eu_extension_cli_takes_the_designer_generation_and_not_a_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    setup = _qsi_eu_setup(tmp_path)
    designer = _designer_generation(
        tmp_path / "designer-ext", [*_EU_BACKTEST, *_EU_LIVE_NEWER]
    )
    arguments = {
        "qsi-refresh-retained-manifest": setup["retained_manifest_path"],
        "qsi-refresh-retained-returns": setup["retained_returns_path"],
        "qsi-subscription-archive": setup["qsi_subscription_archive"],
        "qsi-current-subscription-archive": setup["qsi_current_subscription_archive"],
        "qsi-appendix-workbook": setup["qsi_appendix_workbook"],
        "qsi-price-root": setup["qsi_price_root"],
        "price-extension-json": setup["price_extension_json"],
        "p123-eu-designer-model-generation": designer,
        "output-root": tmp_path / "output",
        "as-of-date": setup["as_of_date"],
    }
    flags = [
        part for key, value in arguments.items() for part in (f"--{key}", str(value))
    ]
    with pytest.raises(SystemExit):
        history.main([*flags, "--p123-eu-strategy-version", DESIGNER_VERSION])
    assert history.main(flags) == 0
    result = json.loads(capsys.readouterr().out)
    assert (
        _verify_refreshed(Path(result["destination"]))["bundle_id"]
        == result["bundle_id"]
    )
    # the flag reached the builder: a dropped argument would build a QSI-only bundle
    destination = Path(result["destination"])
    manifest = json.loads((destination / "manifest.json").read_text(encoding="utf-8"))
    block = manifest["eu_model_live_refresh"]
    assert block["model_live_last"] == "2024-02-22"
    assert (
        block["designer_model_returns_sha256"]
        == hashlib.sha256((designer / "returns.csv").read_bytes()).hexdigest()
    )
    new_rows = [
        row
        for row in csv.DictReader(
            io.StringIO((destination / "returns.csv").read_text(encoding="utf-8"))
        )
        if row["series_id"] == "EU [P123]" and row["date"] > "2024-02-20"
    ]
    assert block["model_live_tail_rows_sha256"] == history._admitted_rows_digest(
        new_rows
    )
    sidecar = json.loads((destination / "sources.local.json").read_bytes())
    assert history.EU_DESIGNER_RETURNS_SOURCE_ID in sidecar["sources"]


def test_qsi_eu_extension_accepts_a_last_live_row_on_the_as_of_date(
    tmp_path: Path,
) -> None:
    """The real case: the designer curve ends on the cutoff itself."""

    setup = _qsi_eu_setup(tmp_path)
    setup["as_of_date"] = "2024-02-22"
    result = _qsi_eu_refresh(tmp_path, setup, [*_EU_BACKTEST, *_EU_LIVE_NEWER])
    manifest = json.loads(
        (Path(str(result["destination"])) / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["eu_model_live_refresh"]["model_live_last"] == "2024-02-22"
    assert manifest["as_of_date"] == "2024-02-22"


def test_eu_designer_curve_refuses_a_catalog_that_differs_from_its_manifest(
    tmp_path: Path,
) -> None:
    generation = _designer_generation(tmp_path, [*_EU_BACKTEST, *_EU_LIVE])
    catalog = generation / "catalog.json"
    manifest_path = generation / "generation.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"].append(
        {
            "artifact_id": "catalog.json",
            "sha256": hashlib.sha256(catalog.read_bytes()).hexdigest(),
            "size_bytes": catalog.stat().st_size,
        }
    )
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    history._p123_eu_designer_curve(generation, DESIGNER_VERSION)
    catalog.write_bytes(catalog.read_bytes().replace(b"2024-02-18", b"2024-02-25"))
    with pytest.raises(history.StrategyHistoryError, match="catalog differs"):
        history._p123_eu_designer_curve(generation, DESIGNER_VERSION)


def _rewrite_manifest(path: Path, edit: Any) -> Path:
    """A self-consistent manifest copy (canonical bytes, recomputed bundle id) after `edit`."""

    manifest = json.loads(path.read_text(encoding="utf-8"))
    edit(manifest)
    manifest.pop("bundle_id")
    manifest["bundle_id"] = hashlib.sha256(
        history.canonical_json_bytes(manifest)
    ).hexdigest()
    out = path.with_name("tampered-manifest.json")
    out.write_bytes(history.canonical_json_bytes(manifest))
    return out


@pytest.mark.parametrize("kept", ["model_live_end", "source_artifacts"])
def test_qsi_eu_extension_replay_rejects_a_definition_that_keeps_the_seed_value(
    tmp_path: Path, kept: str
) -> None:
    """The EU series definition must move with the rows; a seed value left behind is refused."""

    setup = _qsi_eu_setup(tmp_path)
    seed = json.loads(setup["retained_manifest_path"].read_text(encoding="utf-8"))
    seed_eu = next(item for item in seed["series"] if item["series_id"] == "EU [P123]")
    result = _qsi_eu_refresh(tmp_path, setup, [*_EU_BACKTEST, *_EU_LIVE_NEWER])
    combined = Path(str(result["destination"]))

    def edit(manifest: dict[str, Any]) -> None:
        eu = next(i for i in manifest["series"] if i["series_id"] == "EU [P123]")
        assert eu[kept] != seed_eu[kept]
        eu[kept] = seed_eu[kept]

    tampered = _rewrite_manifest(combined / "manifest.json", edit)
    with pytest.raises(history.StrategyHistoryError):
        _verify_refreshed(combined, manifest=tampered)


def test_qsi_eu_extension_build_validates_the_bundle_it_produced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The extended bundle must itself be an admissible seed: validated after the build."""

    setup = _qsi_eu_setup(tmp_path)
    real = history._validated_retained_bundle
    calls: list[bytes] = []

    def spy(manifest_content: bytes, returns_content: bytes) -> Any:
        calls.append(manifest_content)
        # the seed also carries an EU block; only the produced bundle carries the revision
        if b'"qsi_source_revision"' in manifest_content:
            raise history.StrategyHistoryError("injected: produced bundle refused")
        return real(manifest_content, returns_content)

    monkeypatch.setattr(history, "_validated_retained_bundle", spy)
    # the builder itself, not the writer: the replay verifier calls it without a write step
    with pytest.raises(history.StrategyHistoryError, match="injected"):
        history._build_qsi_refresh_bundle(
            **setup,
            eu_designer_model_generation=_designer_generation(
                tmp_path / "designer-ext", [*_EU_BACKTEST, *_EU_LIVE_NEWER]
            ),
        )
    assert any(b'"qsi_source_revision"' in call for call in calls)
