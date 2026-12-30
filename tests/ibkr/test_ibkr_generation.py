from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest
import provider_ledger as ledger

import quant_engine.ibkr.generation as ibkr_generation
from quant_engine.core import (
    AdapterIdentity,
    CoverageClaim,
    CoverageStatus,
    CurrentPointer,
    GenerationManifest,
    PublicationRejectedError,
    SourceArtifact,
    VerificationStatus,
    generation_inventory_sha256,
    publish_generation,
    stage_generation,
)
from quant_engine.core.contracts import canonical_json_bytes
from quant_engine.ibkr import (
    FlexValidationError,
    FlexWebServiceClient,
    IbkrGenerationError,
    TwsExecution,
    TwsPosition,
    TwsSnapshot,
    build_generation,
    declared_exclusion,
    parse_flex_file,
    publish_generation_candidate,
    reconcile_tws_snapshot,
    stage_generation_candidate,
)
from quant_engine.ibkr.flex import _lot_coverage_gaps


def _xml(
    account: str,
    day: date,
    nav: str,
    *,
    cash_account: str | None = None,
    cash_rows: str | None = None,
    omit_section: str | None = None,
    change_nav: str | None = None,
    change_attributes: str = "",
    native_sections: str = "",
) -> str:
    observed = day.isoformat().replace("-", "")
    sections = {
        "AccountInformation": (
            f'<AccountInformation accountId="{account}" currency="USD" />'
        ),
        "CashTransactions": (
            "<CashTransactions>"
            + (
                cash_rows
                or (
                    f'<CashTransaction accountId="{cash_account or account}" '
                    f'levelOfDetail="DETAIL" dateTime="{observed};120000" '
                    f'reportDate="{observed}" '
                    f'transactionID="cash-{observed}" type="Dividends" '
                    'amount="1.25" currency="USD" conid="100" />'
                )
            )
            + "</CashTransactions>"
        ),
        "ChangeInNAV": (
            f'<ChangeInNAV accountId="{account}" endingValue="{change_nav or nav}" '
            f"{change_attributes}/>"
        ),
        "ConversionRates": (
            "<ConversionRates>"
            f'<ConversionRate reportDate="{observed}" fromCurrency="USD" '
            'toCurrency="USD" rate="1" />'
            "</ConversionRates>"
        ),
        "CorporateActions": (
            "<CorporateActions>"
            f'<CorporateAction accountId="{account}" reportDate="{observed}" '
            f'actionID="action-{observed}" type="FS" conid="100" currency="USD" '
            'quantity="4" proceeds="0" />'
            "</CorporateActions>"
        ),
        "EquitySummaryByReportDateInBase": (
            f'<EquitySummaryByReportDateInBase accountId="{account}" '
            f'reportDate="{observed}" total="{nav}" />'
        ),
        "OpenPositions": (
            "<OpenPositions>"
            f'<OpenPosition accountId="{account}" reportDate="{observed}" '
            'levelOfDetail="SUMMARY" conid="100" currency="USD" '
            'position="2" positionValue="20" fxRateToBase="1" symbol="SYNTH" />'
            "</OpenPositions>"
        ),
        "Trades": (
            "<Trades>"
            f'<Trade accountId="{account}" tradeDate="{observed}" '
            f'levelOfDetail="EXECUTION" ibExecID="exec-{observed}" '
            f'transactionID="trade-{observed}" tradeID="trade-{observed}" '
            'conid="100" currency="USD" quantity="1" netCash="-10" '
            'transactionType="ExchTrade" buySell="BUY" />'
            "</Trades>"
        ),
        "Transfers": "<Transfers />",
    }
    body = "".join(value for key, value in sections.items() if key != omit_section)
    body += native_sections
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<FlexQueryResponse type="AF" queryName="SYNTHETIC">'
        '<FlexStatements count="1">'
        f'<FlexStatement accountId="{account}" fromDate="{observed}" '
        f'toDate="{observed}" period="LastBusinessDay">{body}</FlexStatement>'
        "</FlexStatements></FlexQueryResponse>"
    )


def _published_baseline(
    tmp_path: Path, nav_by_date: dict[date, str]
) -> tuple[Path, str, str]:
    root = tmp_path / "accepted-baseline"
    catalog = {
        "accounts": [
            {
                "account_id": "account-ibkr-synthetic",
                "base_currency": "USD",
                "role": "INVESTMENT",
            }
        ],
        "as_of_date": max(nav_by_date).isoformat(),
        "assignments": [
            {
                "account_id": "account-ibkr-synthetic",
                "effective_end": None,
                "effective_start": min(nav_by_date).isoformat(),
                "mapping_status": "MAPPED",
                "strategy_id": "strategy-synthetic",
            }
        ],
        "baseline_schema_version": 1,
        "nav_observations": [
            {
                "account_id": "account-ibkr-synthetic",
                "as_of_date": observed.isoformat(),
                "nav": {"currency": "USD", "status": "AVAILABLE", "value": value},
                "provider": "IBKR",
            }
            for observed, value in sorted(nav_by_date.items())
        ],
    }
    catalog_bytes = canonical_json_bytes(catalog)
    artifact = SourceArtifact(
        artifact_id="normalized/portfolio-baseline.json",
        sha256=hashlib.sha256(catalog_bytes).hexdigest(),
        size_bytes=len(catalog_bytes),
        as_of_date=max(nav_by_date),
        schema_name="portfolio-baseline-catalog",
        schema_version="1",
    )
    manifest = GenerationManifest.build(
        as_of_date=max(nav_by_date),
        adapter=AdapterIdentity("synthetic-baseline", "1"),
        coverage=CoverageClaim(
            status=CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY,
            boundary="synthetic IBKR baseline",
            fact_types=("nav",),
            observed_start=min(nav_by_date),
            observed_end=max(nav_by_date),
        ),
        artifacts=(artifact,),
        verification=VerificationStatus.VERIFIED,
    )
    manifest_path = stage_generation(root, manifest)
    catalog_path = manifest_path.parent / "portfolio-baseline.json"
    catalog_path.write_bytes(catalog_bytes)
    publish_generation(root, manifest.generation_id)
    return root, manifest.generation_id, artifact.sha256


def _spec(tmp_path: Path, *, cash_mismatch: bool = False) -> Path:
    source_root = tmp_path / "legacy-evidence"
    source_root.mkdir()
    nav_by_date: dict[date, str] = {}
    sources: list[dict[str, object]] = []
    for index in range(8):
        observed = date(2026, 1, index + 1)
        nav = str(100 + index)
        nav_by_date[observed] = nav
        path = source_root / f"flex-{index}.xml"
        path.write_text(
            _xml(
                "SYNTH-RAW",
                observed,
                nav,
                cash_account="SYNTH-OTHER" if cash_mismatch and index == 0 else None,
            ),
            encoding="utf-8",
        )
        payload = path.read_bytes()
        sources.append(
            {
                "artifact_id": f"private/flex-{index}.xml",
                "as_of_date": observed.isoformat(),
                "expected_sha256": hashlib.sha256(payload).hexdigest(),
                "expected_size_bytes": len(payload),
                "relative_path": path.name,
                "role": "PRIMARY_FLEX_ACTIVITY",
                "root_id": "legacy",
                "schema_name": "activity-flex",
                "schema_version": "3",
            }
        )
    for index in range(18):
        path = source_root / f"secondary-{index}.txt"
        path.write_text(f"SYNTHETIC {index}\n", encoding="utf-8")
        payload = path.read_bytes()
        sources.append(
            {
                "artifact_id": f"private/secondary-{index}.txt",
                "as_of_date": "2026-01-08",
                "expected_sha256": hashlib.sha256(payload).hexdigest(),
                "expected_size_bytes": len(payload),
                "relative_path": path.name,
                "role": "SECONDARY_RECONCILIATION",
                "root_id": "legacy",
                "schema_name": "synthetic-secondary",
                "schema_version": "1",
            }
        )
    baseline_root, generation_id, catalog_hash = _published_baseline(
        tmp_path, nav_by_date
    )
    spec = {
        "as_of_date": "2026-01-08",
        "baseline": {
            "catalog_sha256": catalog_hash,
            "generation_id": generation_id,
            "root": str(baseline_root.resolve()),
        },
        "minimum_crosswalk_overlap": 2,
        "roots": {"legacy": str(source_root.resolve())},
        "schema_version": 1,
        "sources": sources,
    }
    path = tmp_path / "ibkr-generation-spec.json"
    path.write_bytes(canonical_json_bytes(spec))
    return path


def _refreshed_spec(tmp_path: Path, *, conflicting_overlap: bool = False) -> Path:
    spec_path = _spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    source_root = Path(spec["roots"]["legacy"])
    refresh_path = source_root / "flex-refresh.xml"
    refresh_path.write_text(
        _xml(
            "SYNTH-RAW",
            date(2026, 1, 8),
            "999" if conflicting_overlap else "107",
        ),
        encoding="utf-8",
    )
    refresh_bytes = refresh_path.read_bytes()
    spec["sources"].append(
        {
            "artifact_id": "private/flex-refresh.xml",
            "as_of_date": "2026-01-08",
            "expected_sha256": hashlib.sha256(refresh_bytes).hexdigest(),
            "expected_size_bytes": len(refresh_bytes),
            "relative_path": refresh_path.name,
            "role": "REFRESH_FLEX_ACTIVITY",
            "root_id": "legacy",
            "schema_name": "activity-flex",
            "schema_version": "3",
        }
    )
    snapshot = {
        "account_summaries": [
            {
                "account": "SYNTH-RAW",
                "currency": "BASE",
                "request_id": "1",
                "tag": "NetLiquidation",
                "value": "108",
            }
        ],
        "captured_at_utc": "2026-01-09T20:00:00Z",
        "connection": {"connected": True},
        "current_day_executions": [],
        "errors": [
            {
                "advanced_order_reject_json": "",
                "error_code": 2104,
                "message": "SYNTHETIC INFORMATIONAL STATUS",
                "request_id": "-1",
            }
        ],
        "managed_accounts": ["SYNTH-RAW"],
        "open_orders": [],
        "order_statuses": [],
        "positions": [
            {
                "account": "SYNTH-RAW",
                "average_cost": "10",
                "conid": "100",
                "currency": "USD",
                "exchange": "SYNTH",
                "expiry": "",
                "local_symbol": "SYNTH",
                "multiplier": "",
                "primary_exchange": "SYNTH",
                "quantity": "2",
                "security_type": "STK",
                "symbol": "SYNTH",
                "trading_class": "SYNTH",
            }
        ],
        "request_results": [
            {"completed": True, "name": name}
            for name in (
                "account_summary",
                "all_api_open_orders",
                "current_day_executions",
                "positions",
            )
        ],
        "run_id": "tws-synthetic",
        "schema_version": 1,
    }
    snapshot_path = source_root / "tws-snapshot.json"
    snapshot_path.write_bytes(canonical_json_bytes(snapshot))
    snapshot_bytes = snapshot_path.read_bytes()
    spec["sources"].append(
        {
            "artifact_id": "private/tws-snapshot.json",
            "as_of_date": "2026-01-09",
            "expected_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
            "expected_size_bytes": len(snapshot_bytes),
            "relative_path": snapshot_path.name,
            "role": "TWS_CURRENT_SNAPSHOT",
            "root_id": "legacy",
            "schema_name": "ibkr-tws-read-snapshot",
            "schema_version": "1",
        }
    )
    spec["as_of_date"] = "2026-01-09"
    spec["schema_version"] = 2
    spec_path.write_bytes(canonical_json_bytes(spec))
    return spec_path


def test_parser_rejects_missing_section_nav_mismatch_and_truncation(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "missing.xml"
    missing.write_text(
        _xml("SYNTH-RAW", date(2026, 1, 1), "100", omit_section="Transfers"),
        encoding="utf-8",
    )
    with pytest.raises(FlexValidationError, match="sections missing"):
        parse_flex_file(missing, artifact_id="synthetic/missing.xml")

    mismatch = tmp_path / "mismatch.xml"
    mismatch.write_text(
        _xml("SYNTH-RAW", date(2026, 1, 1), "100", change_nav="99"),
        encoding="utf-8",
    )
    with pytest.raises(FlexValidationError, match="NAV total differs"):
        parse_flex_file(mismatch, artifact_id="synthetic/mismatch.xml")

    truncated = tmp_path / "truncated.xml"
    truncated.write_text("<FlexQueryResponse", encoding="utf-8")
    with pytest.raises(FlexValidationError, match="malformed or truncated"):
        parse_flex_file(truncated, artifact_id="synthetic/truncated.xml")

    declaration = tmp_path / "declaration.xml"
    declaration.write_text(
        "<!--" + ("SYNTHETIC" * 600) + "--><!DOCTYPE FlexQueryResponse>",
        encoding="utf-8",
    )
    with pytest.raises(FlexValidationError, match="DTD and entity"):
        parse_flex_file(declaration, artifact_id="synthetic/declaration.xml")


def test_change_in_nav_accounting_components_are_normalized_with_source_keys(
    tmp_path: Path,
) -> None:
    """Synthetic ChangeInNAV facts retain their source accounting identity."""

    path = tmp_path / "b1-change-in-nav.xml"
    path.write_text(
        _xml(
            "SYNTH-RAW",
            date(2026, 1, 5),
            "38000",
            change_attributes=(
                'toDate="20260105" startingValue="35000" '
                'depositsWithdrawals="0" assetTransfers="0" '
                'internalCashTransfers="0" mtm="3000" interest="10" '
                'advisorFees="-5" commissions="-3" dividends="2" '
                'changeInDividendAccruals="1" fxTranslation="-5" '
                'twr="0.0857142857" '
            ),
        ),
        encoding="utf-8",
    )
    statement = parse_flex_file(
        path, artifact_id="synthetic/b1-change-in-nav.xml"
    ).statements[0]

    catalog = ibkr_generation._normalize(
        [statement],
        {
            "accounts": [
                {
                    "account_id": "account-ibkr-synthetic",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                }
            ],
            "assignments": [],
        },
        {"SYNTH-RAW": "account-ibkr-synthetic"},
        [],
        frozenset(),
        0,
        None,
    )

    assert catalog["change_in_nav_observations"] == [
        {
            "account_id": "account-ibkr-synthetic",
            "accounting_date": "2026-01-05",
            "components": [
                {"source_component_key": "advisorFees", "value": "-5"},
                {"source_component_key": "assetTransfers", "value": "0"},
                {
                    "source_component_key": "changeInDividendAccruals",
                    "value": "1",
                },
                {"source_component_key": "commissions", "value": "-3"},
                {"source_component_key": "depositsWithdrawals", "value": "0"},
                {"source_component_key": "dividends", "value": "2"},
                {"source_component_key": "fxTranslation", "value": "-5"},
                {"source_component_key": "interest", "value": "10"},
                {
                    "source_component_key": "internalCashTransfers",
                    "value": "0",
                },
                {"source_component_key": "mtm", "value": "3000"},
            ],
            "currency": "USD",
            "ending_nav": "38000",
            "identity_tolerance": "0.01",
            "opening_nav": "35000",
            "source_artifact_id": "synthetic/b1-change-in-nav.xml",
            "source_record_id": "change-in-nav:account-ibkr-synthetic:2026-01-05",
        }
    ]


def test_change_in_nav_normalization_reaches_pre_epoch_ledger(
    tmp_path: Path,
) -> None:
    """Synthetic weekday statements carry source components into B1 anchors."""

    account = "account-ibkr-synthetic"
    strategy = "synthetic-b1-strategy"
    friday = tmp_path / "b1-friday.xml"
    friday.write_text(
        _xml(
            "SYNTH-RAW",
            date(2026, 1, 9),
            "38000",
            cash_rows=(
                '<CashTransaction accountId="SYNTH-RAW" levelOfDetail="DETAIL" '
                'dateTime="20260109;120000" reportDate="20260109" '
                'transactionID="synthetic-b1-deposit" type="Deposits/Withdrawals" '
                'amount="35000" currency="USD" />'
            ),
            change_attributes=(
                'toDate="20260109" startingValue="0" '
                'depositsWithdrawals="35000" interest="10" advisorFees="-5" '
                'commissions="-3" dividends="2" changeInDividendAccruals="1" '
                'fxTranslation="-5" mtm="3000" twr="0.0857142857" '
            ),
        ),
        encoding="utf-8",
    )
    monday = tmp_path / "b1-monday.xml"
    monday.write_text(
        _xml(
            "SYNTH-RAW",
            date(2026, 1, 12),
            "38000",
            change_attributes='toDate="20260112" startingValue="38000" ',
        ),
        encoding="utf-8",
    )
    baseline = {
        "accounts": [
            {"account_id": account, "base_currency": "USD", "role": "INVESTMENT"}
        ],
        "assignments": [
            {
                "account_id": account,
                "effective_start": "2026-01-22",
                "mapping_status": "MAPPED",
                "strategy_id": strategy,
            }
        ],
    }
    catalog = ibkr_generation._normalize(
        [
            parse_flex_file(friday, artifact_id="synthetic/b1-friday.xml").statements[
                0
            ],
            parse_flex_file(monday, artifact_id="synthetic/b1-monday.xml").statements[
                0
            ],
        ],
        baseline,
        {"SYNTH-RAW": account},
        [],
        frozenset(),
        0,
        None,
    )

    anchors = ledger._ibkr_capital_anchors(
        "synthetic-b1-generation",
        catalog,
        {account},
        {strategy},
        {account: baseline["assignments"]},
    )

    assert [
        (item["amount"]["value"], item["opening_nav"]["value"]) for item in anchors
    ] == [("35000", "38000")]


def test_summary_cash_observations_are_excluded_without_dropping_detail_flows(
    tmp_path: Path,
) -> None:
    xml = _xml(
        "SYNTH-RAW",
        date(2026, 1, 5),
        "100",
        cash_rows=(
            '<CashTransaction accountId="-" levelOfDetail="SUMMARY" '
            'dateTime="20260105;120000" reportDate="20260105" '
            'type="Deposits/Withdrawals" '
            'amount="35000" currency="USD" />'
            '<CashTransaction accountId="SYNTH-RAW" levelOfDetail="DETAIL" '
            'dateTime="20260105;120001" reportDate="20260105" '
            'transactionID="detail-30000" '
            'type="Deposits/Withdrawals" amount="30000" currency="USD" />'
            '<CashTransaction accountId="SYNTH-RAW" levelOfDetail="DETAIL" '
            'dateTime="20260105;120002" reportDate="20260105" '
            'transactionID="detail-5000" '
            'type="Deposits/Withdrawals" amount="5000" currency="USD" />'
        ),
    )
    path = tmp_path / "summary-and-details.xml"
    path.write_text(xml, encoding="utf-8")

    document = parse_flex_file(path, artifact_id="synthetic/summary-and-details.xml")
    statement = document.statements[0]
    assert [cash.level_of_detail for cash in statement.cash_transactions] == [
        "SUMMARY",
        "DETAIL",
        "DETAIL",
    ]

    catalog = ibkr_generation._normalize(
        [statement],
        {
            "accounts": [
                {
                    "account_id": "account-ibkr-synthetic",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                }
            ],
            "assignments": [
                {
                    "account_id": "account-ibkr-synthetic",
                    "effective_end": None,
                    "effective_start": "2026-01-01",
                    "mapping_status": "MAPPED",
                    "strategy_id": "strategy-synthetic",
                }
            ],
        },
        {"SYNTH-RAW": "account-ibkr-synthetic"},
        [],
        frozenset(),
        0,
        None,
    )
    assert sorted(flow["amount"]["value"] for flow in catalog["flows"]) == [
        "30000",
        "5000",
    ]
    assert sum(
        Decimal(flow["amount"]["value"]) for flow in catalog["flows"]
    ) == Decimal("35000")


def test_cross_report_summary_aggregate_is_not_an_additional_cash_flow(
    tmp_path: Path,
) -> None:
    xml = _xml(
        "SYNTH-RAW",
        date(2025, 11, 25),
        "100",
        cash_rows=(
            '<CashTransaction accountId="-" levelOfDetail="SUMMARY" '
            'dateTime="20251125;120000" reportDate="20251202" '
            'type="Deposits/Withdrawals" amount="1677.54" currency="USD" />'
            '<CashTransaction accountId="SYNTH-RAW" levelOfDetail="DETAIL" '
            'dateTime="20251124;153614" reportDate="20251202" '
            'transactionID="cancel-3572" type="Deposits/Withdrawals" '
            'amount="-3572.46" currency="USD" />'
            '<CashTransaction accountId="SYNTH-RAW" levelOfDetail="DETAIL" '
            'dateTime="20251125;120001" reportDate="20251202" '
            'transactionID="deposit-5250" type="Deposits/Withdrawals" '
            'amount="5250" currency="USD" />'
        ),
    )
    path = tmp_path / "cross-report-summary.xml"
    path.write_text(xml, encoding="utf-8")
    statement = parse_flex_file(
        path, artifact_id="synthetic/cross-report-summary.xml"
    ).statements[0]

    catalog = ibkr_generation._normalize(
        [statement],
        {
            "accounts": [
                {
                    "account_id": "account-ibkr-synthetic",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                }
            ],
            "assignments": [],
        },
        {"SYNTH-RAW": "account-ibkr-synthetic"},
        [],
        frozenset(),
        0,
        None,
    )
    assert sorted(flow["amount"]["value"] for flow in catalog["flows"]) == [
        "-3572.46",
        "5250",
    ]
    assert sum(
        Decimal(flow["amount"]["value"]) for flow in catalog["flows"]
    ) == Decimal("1677.54")


def _position_transfer_statement(
    tmp_path: Path,
    *,
    raw_account: str,
    direction: str,
    position_amount_in_base: str | None,
    cash_transfer: str | None = "0",
    observed: date = date(2026, 1, 8),
    event_day: date | None = None,
    conid: str = "100",
    statement_base_currency: str = "USD",
    transfer_type: str = "INTERNAL",
) -> object:
    event_day = event_day or observed
    report_day = observed.isoformat().replace("-", "")
    attributes = [
        f'accountId="{raw_account}"',
        f'dateTime="{event_day.isoformat().replace("-", "")};120000"',
        f'reportDate="{report_day}"',
        'transactionID="paired-position-transfer"',
        f'type="{transfer_type}"',
        f'direction="{direction}"',
        'currency="EUR"',
        f'conid="{conid}"',
        'quantity="7"',
    ]
    if cash_transfer is not None:
        attributes.append(f'cashTransfer="{cash_transfer}"')
    if position_amount_in_base is not None:
        attributes.append(f'positionAmountInBase="{position_amount_in_base}"')
    xml = _xml(raw_account, observed, "100").replace(
        "<Transfers />", f"<Transfers><Transfer {' '.join(attributes)} /></Transfers>"
    )
    if statement_base_currency != "USD":
        xml = xml.replace('currency="USD"', f'currency="{statement_base_currency}"')
    path = tmp_path / f"{raw_account}-{direction}-{conid}.xml"
    path.write_text(xml, encoding="utf-8")
    return parse_flex_file(path, artifact_id=f"synthetic/{path.name}").statements[0]


def _normalize_position_transfer_pair(
    statements: list[object],
) -> dict[str, object]:
    base_currency_by_raw_account = {
        statement.raw_account_id: statement.base_currency for statement in statements
    }
    return ibkr_generation._normalize(
        statements,
        {
            "accounts": [
                {
                    "account_id": "account-in",
                    "base_currency": base_currency_by_raw_account.get("RAW-IN", "USD"),
                    "role": "INVESTMENT",
                },
                {
                    "account_id": "account-out",
                    "base_currency": base_currency_by_raw_account.get("RAW-OUT", "USD"),
                    "role": "INVESTMENT",
                },
            ],
            "assignments": [
                {
                    "account_id": "account-in",
                    "effective_end": None,
                    "effective_start": "2026-01-01",
                    "mapping_status": "MAPPED",
                    "strategy_id": "strategy-in",
                },
                {
                    "account_id": "account-out",
                    "effective_end": None,
                    "effective_start": "2026-01-01",
                    "mapping_status": "MAPPED",
                    "strategy_id": "strategy-out",
                },
            ],
        },
        {"RAW-IN": "account-in", "RAW-OUT": "account-out"},
        [],
        frozenset(),
        0,
        None,
    )


def test_transfer_preserves_distinct_cash_and_nav_recognition_dates(
    tmp_path: Path,
) -> None:
    """Moving the flow onto its transaction date would fabricate a daily return."""

    statement = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-IN",
        direction="IN",
        position_amount_in_base=None,
        cash_transfer="4495.93",
        observed=date(2026, 1, 23),
        event_day=date(2026, 1, 22),
    )

    assert statement.transfers[0].event_date == date(2026, 1, 22)
    assert statement.transfers[0].nav_recognition_date == date(2026, 1, 23)
    flow = _normalize_position_transfer_pair([statement])["flows"][0]
    assert {
        "amount": flow["amount"],
        "event_date": flow["event_date"],
        "nav_recognition_date": flow["nav_recognition_date"],
    } == {
        "amount": {"currency": "EUR", "status": "AVAILABLE", "value": "4495.93"},
        "event_date": "2026-01-22",
        "nav_recognition_date": "2026-01-23",
    }


def test_cash_flow_preserves_distinct_cash_and_nav_recognition_dates(
    tmp_path: Path,
) -> None:
    """A corrected or delayed cash row belongs to its provider report-date NAV."""

    path = tmp_path / "cash-report-date.xml"
    path.write_text(
        _xml(
            "RAW-IN",
            date(2026, 1, 23),
            "100",
            cash_rows=(
                '<CashTransaction accountId="RAW-IN" levelOfDetail="DETAIL" '
                'dateTime="20260122;120000" reportDate="20260123" '
                'transactionID="cash-report-date" type="Deposits/Withdrawals" '
                'amount="4495.93" currency="USD" />'
            ),
        ),
        encoding="utf-8",
    )
    statement = parse_flex_file(
        path, artifact_id="synthetic/cash-report-date.xml"
    ).statements[0]

    assert statement.cash_transactions[0].event_date == date(2026, 1, 22)
    assert statement.cash_transactions[0].nav_recognition_date == date(2026, 1, 23)
    flow = _normalize_position_transfer_pair([statement])["flows"][0]
    assert {
        "amount": flow["amount"],
        "event_date": flow["event_date"],
        "nav_recognition_date": flow["nav_recognition_date"],
    } == {
        "amount": {"currency": "USD", "status": "AVAILABLE", "value": "4495.93"},
        "event_date": "2026-01-22",
        "nav_recognition_date": "2026-01-23",
    }


def test_position_transfer_base_valuation_is_exactly_parsed_and_projected(
    tmp_path: Path,
) -> None:
    incoming = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-IN",
        direction="IN",
        position_amount_in_base="125.50",
        cash_transfer=None,
    )
    outgoing = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-OUT",
        direction="OUT",
        position_amount_in_base="-125.50",
    )
    assert incoming.transfers[0].position_amount_in_base == Decimal("125.50")
    assert outgoing.transfers[0].position_amount_in_base == Decimal("-125.50")

    catalog = _normalize_position_transfer_pair([incoming, outgoing])
    flows = {flow["account_id"]: flow for flow in catalog["flows"]}
    assert flows["account-in"]["amount"] == {
        "currency": "USD",
        "status": "AVAILABLE",
        "value": "125.5",
    }
    assert flows["account-out"]["amount"] == {
        "currency": "USD",
        "status": "AVAILABLE",
        "value": "-125.5",
    }
    assert {flow["value_basis"] for flow in flows.values()} == {
        "POSITION_AMOUNT_IN_BASE"
    }
    assert len({flow["provider_activity_id_sha256"] for flow in flows.values()}) == 1


def test_corrected_p123_eu_position_base_legs_are_eight_safe_internal_pairs(
    tmp_path: Path,
) -> None:
    corrected_inbound_values = (
        "437.955903",
        "486.181872",
        "750.841696",
        "673.887004",
        "890.336665",
        "600.0507",
        "871.356816",
        "2111.143419",
    )
    inbound_total = Decimal()

    for index, inbound_value in enumerate(corrected_inbound_values):
        incoming = _position_transfer_statement(
            tmp_path,
            raw_account="RAW-IN",
            direction="IN",
            position_amount_in_base=inbound_value,
            conid=str(100 + index),
        )
        outgoing = _position_transfer_statement(
            tmp_path,
            raw_account="RAW-OUT",
            direction="OUT",
            position_amount_in_base=f"-{inbound_value}",
            conid=str(100 + index),
        )
        flows = _normalize_position_transfer_pair([incoming, outgoing])["flows"]

        assert len(flows) == 2
        assert {flow["provider_account_scope"] for flow in flows} == {
            "STATEMENT_ACCOUNT"
        }
        assert {flow["value_basis"] for flow in flows} == {"POSITION_AMOUNT_IN_BASE"}
        assert sum(Decimal(flow["amount"]["value"]) for flow in flows) == Decimal("0")
        inbound_total += Decimal(inbound_value)

    assert inbound_total == Decimal("6821.754075")


def test_retained_p123_eu_position_transfers_project_exact_source_base_values() -> None:
    """The eight admission inputs must come from the retained Flex bytes.

    This is deliberately not a helper-XML test.  The checked source files live
    outside the repository because they are large provider records; when they
    are mounted, their pinned identity and the production parser/normalizer
    jointly prove the actual P123-EU legs.  CI environments without the
    retained governed input skip this integration check rather than replacing
    it with a synthetic surrogate.
    """

    configured_root = os.environ.get("QE_RETAINED_DATA_IBKR", "").strip()
    if not configured_root:
        pytest.skip(
            "QE_RETAINED_DATA_IBKR does not name the retained dataIBKR root "
            "(explicit opt-in; no sibling-folder probing)"
        )
    retained_root = Path(configured_root) / "source-runs" / "legacy-20260731" / "files"
    source_files = {
        "legacy/legacy-001.xml": (
            retained_root / "AllAccounts_Accounting_XML_20251231.xml",
            "310dc4b16baf9e6ec73681e1141bcf51ba89a54568478214b73cd258684e85f6",
        ),
        "legacy/legacy-003.xml": (
            retained_root / "AllAccounts_Accounting_XML_20260228.xml",
            "e74518339486f07bbab188387cffb5eccec50bf9e5c9de01fd32895d01e2e6ef",
        ),
    }
    assert all(path.is_file() for path, _ in source_files.values()), retained_root
    assert {
        artifact_id: hashlib.sha256(path.read_bytes()).hexdigest()
        for artifact_id, (path, _) in source_files.items()
    } == {artifact_id: digest for artifact_id, (_, digest) in source_files.items()}

    expected_inbound = {
        "36378355039": Decimal("486.181872"),
        "36378355352": Decimal("750.841696"),
        "36378355327": Decimal("673.887004"),
        "36378355342": Decimal("890.336665"),
        "36378355309": Decimal("600.050700"),
        "36378355151": Decimal("437.955903"),
        "36378355273": Decimal("871.356816"),
        "38179693869": Decimal("2111.143419"),
    }
    statements = []
    for artifact_id, (path, _) in source_files.items():
        document = parse_flex_file(path, artifact_id=artifact_id)
        for statement in document.statements:
            transfers = tuple(
                transfer
                for transfer in statement.transfers
                if transfer.transaction_id in expected_inbound
            )
            if transfers:
                statements.append(replace(statement, transfers=transfers))

    catalog = ibkr_generation._normalize(
        statements,
        {
            "accounts": [
                {
                    "account_id": "account-source-counterpart",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                },
                {
                    "account_id": "account-source-p123-eu",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                },
            ],
            "assignments": [
                {
                    "account_id": "account-source-p123-eu",
                    "effective_end": None,
                    "effective_start": "2025-11-20",
                    "mapping_status": "MAPPED",
                    "strategy_id": "p123-eu",
                }
            ],
        },
        {
            "U21991024": "account-source-counterpart",
            "U22509054": "account-source-p123-eu",
        },
        [],
        frozenset(),
        0,
        None,
    )
    eu_flows = [
        flow
        for flow in catalog["flows"]
        if flow["account_id"] == "account-source-p123-eu"
    ]
    counterpart_flows = [
        flow
        for flow in catalog["flows"]
        if flow["account_id"] == "account-source-counterpart"
    ]
    assert len(eu_flows) == len(expected_inbound) == 8
    assert len(counterpart_flows) == len(expected_inbound)
    assert {flow["mapping_status"] for flow in eu_flows} == {"MAPPED"}
    assert {flow["strategy_id"] for flow in eu_flows} == {"p123-eu"}
    assert {flow["mapping_status"] for flow in counterpart_flows} == {"UNMAPPED"}
    assert {flow["strategy_id"] for flow in counterpart_flows} == {None}
    assert {flow["value_basis"] for flow in eu_flows} == {"POSITION_AMOUNT_IN_BASE"}
    inbound_by_activity = {
        flow["provider_activity_id_sha256"]: Decimal(flow["amount"]["value"])
        for flow in eu_flows
    }
    assert inbound_by_activity == {
        hashlib.sha256(activity.encode()).hexdigest(): amount
        for activity, amount in expected_inbound.items()
    }
    assert sum(inbound_by_activity.values()) == Decimal("6821.754075")
    assert sum(
        Decimal(flow["amount"]["value"]) for flow in counterpart_flows
    ) == Decimal("-6821.754075")


@pytest.mark.parametrize(
    ("peer_value", "peer_conid"),
    [("-125.51", "100"), ("-125.50", "101")],
)
def test_position_transfer_base_valuation_requires_an_exact_cross_account_pair(
    tmp_path: Path, peer_value: str, peer_conid: str
) -> None:
    incoming = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-IN",
        direction="IN",
        position_amount_in_base="125.50",
    )
    outgoing = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-OUT",
        direction="OUT",
        position_amount_in_base=peer_value,
        conid=peer_conid,
    )

    catalog = _normalize_position_transfer_pair([incoming, outgoing])
    assert all(flow["amount"]["status"] == "UNAVAILABLE" for flow in catalog["flows"])
    assert all("value_basis" not in flow for flow in catalog["flows"])


@pytest.mark.parametrize(
    (
        "incoming_type",
        "outgoing_type",
        "incoming_value",
        "outgoing_value",
        "outgoing_base_currency",
    ),
    [
        ("EXTERNAL", "EXTERNAL", "125.50", "-125.50", "USD"),
        ("INTERNAL", "INTERNAL", "125.50", "-125.50", "EUR"),
        ("INTERNAL", "INTERNAL", "-125.50", "125.50", "USD"),
    ],
    ids=(
        "external_transfer",
        "mismatched_statement_base_currency",
        "reversed_direction_signs",
    ),
)
def test_position_transfer_base_valuation_rejects_noninternal_cross_currency_or_reversed_sign_pairs(
    tmp_path: Path,
    incoming_type: str,
    outgoing_type: str,
    incoming_value: str,
    outgoing_value: str,
    outgoing_base_currency: str,
) -> None:
    incoming = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-IN",
        direction="IN",
        position_amount_in_base=incoming_value,
        transfer_type=incoming_type,
    )
    outgoing = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-OUT",
        direction="OUT",
        position_amount_in_base=outgoing_value,
        statement_base_currency=outgoing_base_currency,
        transfer_type=outgoing_type,
    )

    catalog = _normalize_position_transfer_pair([incoming, outgoing])
    assert all(flow["amount"]["status"] == "UNAVAILABLE" for flow in catalog["flows"])
    assert all("value_basis" not in flow for flow in catalog["flows"])


def test_position_transfer_missing_base_valuation_stays_unavailable_and_cash_wins(
    tmp_path: Path,
) -> None:
    missing = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-IN",
        direction="IN",
        position_amount_in_base=None,
    )
    peer = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-OUT",
        direction="OUT",
        position_amount_in_base="-125.50",
    )
    missing_catalog = _normalize_position_transfer_pair([missing, peer])
    assert all(
        flow["amount"] == {"currency": "EUR", "status": "UNAVAILABLE", "value": None}
        for flow in missing_catalog["flows"]
    )

    cash = _position_transfer_statement(
        tmp_path,
        raw_account="RAW-IN",
        direction="IN",
        position_amount_in_base="125.50",
        cash_transfer="99.25",
    )
    cash_catalog = _normalize_position_transfer_pair([cash])
    assert cash_catalog["flows"][0]["amount"] == {
        "currency": "EUR",
        "status": "AVAILABLE",
        "value": "99.25",
    }
    assert "value_basis" not in cash_catalog["flows"][0]


def test_build_is_deterministic_and_account_scope_exception_is_explicit(
    tmp_path: Path,
) -> None:
    spec_path = _spec(tmp_path, cash_mismatch=True)
    first, first_manifest, first_bytes = build_generation(spec_path)
    second, second_manifest, second_bytes = build_generation(spec_path)
    assert first_bytes == second_bytes
    assert first_manifest.generation_id == second_manifest.generation_id
    assert first_manifest.coverage.status is CoverageStatus.PARTIAL
    assert not any(
        "CorporateAction" in gap for gap in first_manifest.coverage.known_gaps
    )
    assert first == second
    corporate_coverage = next(
        item
        for item in first["fact_coverage"]
        if item["fact_type"] == "CORPORATE_ACTION_PROJECTION"
    )
    assert corporate_coverage == {
        "fact_type": "CORPORATE_ACTION_PROJECTION",
        "known_gaps": [],
        "status": "COMPLETE_WITHIN_DECLARED_BOUNDARY",
    }
    assert first["corporate_actions"][0]["amount"] == {
        "currency": "USD",
        "status": "AVAILABLE",
        "value": "0",
    }
    assert first["corporate_actions"][0]["mapping_status"] == "MAPPED"
    scope = next(
        item
        for item in first["fact_coverage"]
        if item["fact_type"] == "PROVIDER_ACCOUNT_SCOPE"
    )
    assert scope["status"] == "PARTIAL"
    exception = next(
        item
        for item in first["reconciliation_checks"]
        if item["check_id"] == "activity-account-scope"
    )
    assert exception == {
        "check_id": "activity-account-scope",
        "exception_count": 1,
        "status": "REVIEW",
    }
    serialized = first_bytes.decode("utf-8")
    assert "SYNTH-RAW" not in serialized
    assert "SYNTH-OTHER" not in serialized


def test_partial_candidate_stages_but_cannot_publish(tmp_path: Path) -> None:
    spec_path = _spec(tmp_path)
    output = tmp_path / "ibkr-private-output"
    result = stage_generation_candidate(spec_path, output)
    assert result["coverage_status"] == "PARTIAL"
    assert not (output / "CURRENT.json").exists()
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation(output, str(result["generation_id"]))


def test_refresh_and_tws_snapshot_are_reconciled_without_identifiers(
    tmp_path: Path,
) -> None:
    spec_path = _refreshed_spec(tmp_path)
    first, first_manifest, first_bytes = build_generation(spec_path)
    second, second_manifest, second_bytes = build_generation(spec_path)
    assert first_bytes == second_bytes
    assert first_manifest.generation_id == second_manifest.generation_id
    assert first["catalog_schema_version"] == 8
    assert {row["value_basis"] for row in first["nav_observations"]} == {
        "ACCOUNT_TOTAL"
    }
    assert first["tws_current_state"]["status"] == "CAPTURED"
    assert first["tws_current_state"]["position_count"] == 1
    assert len(first["tws_current_positions"]) == 1
    assert len(first["tws_account_values"]) == 1
    refresh = next(
        item
        for item in first["reconciliation_checks"]
        if item["check_id"] == "flex-refresh-overlap"
    )
    assert refresh == {
        "check_id": "flex-refresh-overlap",
        "record_count": 1,
        "status": "PASS",
    }
    tws = next(
        item
        for item in first["reconciliation_checks"]
        if item["check_id"] == "tws-current-overlap"
    )
    assert tws["account_identity_status"] == "PASS"
    assert tws["overlap_account_count"] == 1
    assert "SYNTH-RAW" not in first_bytes.decode("utf-8")


def test_activity_flex_schema_is_bound_exclusively_to_flex_roles(
    tmp_path: Path,
) -> None:
    spec_path = _spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    primary = next(
        item for item in spec["sources"] if item["role"] == "PRIMARY_FLEX_ACTIVITY"
    )
    primary["schema_name"] = "synthetic-flex"
    spec_path.write_bytes(canonical_json_bytes(spec))
    with pytest.raises(IbkrGenerationError, match="source schema is invalid for role"):
        build_generation(spec_path)

    reserved_root = tmp_path / "reserved-schema"
    reserved_root.mkdir()
    spec_path = _spec(reserved_root)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    secondary = next(
        item for item in spec["sources"] if item["role"] == "SECONDARY_RECONCILIATION"
    )
    secondary["schema_name"] = "activity-flex"
    spec_path.write_bytes(canonical_json_bytes(spec))
    with pytest.raises(IbkrGenerationError, match="source schema is invalid for role"):
        build_generation(spec_path)


def test_conflicting_flex_refresh_fails_closed(tmp_path: Path) -> None:
    spec_path = _refreshed_spec(tmp_path, conflicting_overlap=True)
    with pytest.raises(IbkrGenerationError, match="refresh conflicts"):
        build_generation(spec_path)


def _multi_day_xml(account: str, days: list[tuple[date, str]]) -> str:
    slices = []
    for day, nav in days:
        single = _xml(account, day, nav)
        slices.append(
            single[single.index("<FlexStatement ") : single.index("</FlexStatements>")]
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<FlexQueryResponse type="AF" queryName="SYNTHETIC">'
        f'<FlexStatements count="{len(slices)}">'
        + "".join(slices)
        + "</FlexStatements></FlexQueryResponse>"
    )


def _chained_refresh_spec(
    tmp_path: Path, second_refresh_days: list[tuple[date, str]]
) -> Path:
    spec_path = _refreshed_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    source_root = Path(spec["roots"]["legacy"])
    path = source_root / "flex-refresh-second.xml"
    path.write_text(
        _multi_day_xml("SYNTH-RAW", second_refresh_days),
        encoding="utf-8",
    )
    payload = path.read_bytes()
    last_day = max(day for day, _ in second_refresh_days)
    spec["sources"].append(
        {
            "artifact_id": "private/flex-refresh-second.xml",
            "as_of_date": last_day.isoformat(),
            "expected_sha256": hashlib.sha256(payload).hexdigest(),
            "expected_size_bytes": len(payload),
            "relative_path": path.name,
            "role": "REFRESH_FLEX_ACTIVITY",
            "root_id": "legacy",
            "schema_name": "activity-flex",
            "schema_version": "3",
        }
    )
    spec["as_of_date"] = max(spec["as_of_date"], last_day.isoformat())
    spec_path.write_bytes(canonical_json_bytes(spec))
    return spec_path


def test_chained_refresh_statements_with_overlap_build(tmp_path: Path) -> None:
    spec_path = _chained_refresh_spec(
        tmp_path,
        [(date(2026, 1, 8), "107"), (date(2026, 1, 9), "108")],
    )
    catalog, manifest, catalog_bytes = build_generation(spec_path)
    refresh = next(
        item
        for item in catalog["reconciliation_checks"]
        if item["check_id"] == "flex-refresh-overlap"
    )
    assert refresh == {
        "check_id": "flex-refresh-overlap",
        "record_count": 2,
        "status": "PASS",
    }
    assert max(
        date.fromisoformat(row["as_of_date"]) for row in catalog["nav_observations"]
    ) == date(2026, 1, 9)
    rebuilt, rebuilt_manifest, rebuilt_bytes = build_generation(spec_path)
    assert rebuilt_bytes == catalog_bytes
    assert rebuilt_manifest.generation_id == manifest.generation_id
    assert rebuilt == catalog


def test_conflicting_second_refresh_still_fails_closed(tmp_path: Path) -> None:
    spec_path = _chained_refresh_spec(
        tmp_path,
        [(date(2026, 1, 8), "999"), (date(2026, 1, 9), "108")],
    )
    with pytest.raises(IbkrGenerationError, match="refresh conflicts"):
        build_generation(spec_path)


def test_refresh_chain_calendar_hole_is_retained_in_coverage(tmp_path: Path) -> None:
    spec_path = _chained_refresh_spec(tmp_path, [(date(2026, 1, 14), "114")])
    catalog, manifest, _ = build_generation(spec_path)
    coverage = next(
        item
        for item in catalog["fact_coverage"]
        if item["fact_type"] == "FLEX_FINALIZED_HISTORY"
    )
    assert coverage["status"] == "PARTIAL"
    assert coverage["known_gaps"] == [
        "missing weekday statement for account-ibkr-synthetic: 2026-01-08 to 2026-01-14"
    ]
    assert len(coverage["accounts"][0]["intervals"]) == 2
    assert manifest.coverage.status.value == "PARTIAL"


def test_standalone_monday_wednesday_statements_do_not_cover_tuesday(
    tmp_path: Path,
) -> None:
    monday_path = tmp_path / "monday.xml"
    wednesday_path = tmp_path / "wednesday.xml"
    monday_path.write_text(_xml("SYNTH-RAW", date(2026, 1, 5), "100"), encoding="utf-8")
    wednesday_path.write_text(
        _xml("SYNTH-RAW", date(2026, 1, 7), "101"), encoding="utf-8"
    )
    statements = [
        parse_flex_file(monday_path, artifact_id="selected/monday.xml").statements[0],
        parse_flex_file(
            wednesday_path, artifact_id="selected/wednesday.xml"
        ).statements[0],
    ]
    coverage = ibkr_generation._flex_history_coverage(
        statements, {"SYNTH-RAW": "account-ibkr-synthetic"}
    )
    assert coverage["status"] == "PARTIAL"
    assert [
        (item["effective_start"], item["effective_end"])
        for item in coverage["accounts"][0]["intervals"]
    ] == [("2026-01-05", "2026-01-05"), ("2026-01-07", "2026-01-07")]


def test_single_refresh_still_builds(tmp_path: Path) -> None:
    spec_path = _refreshed_spec(tmp_path)
    catalog, _, _ = build_generation(spec_path)
    assert max(
        date.fromisoformat(row["as_of_date"]) for row in catalog["nav_observations"]
    ) == date(2026, 1, 8)


def test_crosswalk_ambiguity_fails_closed(tmp_path: Path) -> None:
    spec_path = _spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    baseline_root = Path(spec["baseline"]["root"])
    generation_id = spec["baseline"]["generation_id"]
    baseline_path = (
        baseline_root / "generations" / generation_id / "portfolio-baseline.json"
    )
    catalog = json.loads(baseline_path.read_text(encoding="utf-8"))
    duplicate = dict(catalog["accounts"][0])
    duplicate["account_id"] = "account-ibkr-duplicate"
    catalog["accounts"].append(duplicate)
    for row in list(catalog["nav_observations"]):
        copied = dict(row)
        copied["account_id"] = "account-ibkr-duplicate"
        catalog["nav_observations"].append(copied)
    tampered = canonical_json_bytes(catalog)
    baseline_path.write_bytes(tampered)
    pointer_path = baseline_root / "CURRENT.json"
    pointer = CurrentPointer.from_json_bytes(pointer_path.read_bytes())
    pointer_path.write_bytes(
        CurrentPointer(
            generation_id=pointer.generation_id,
            manifest_sha256=pointer.manifest_sha256,
            artifact_inventory_sha256=generation_inventory_sha256(
                baseline_root, pointer.generation_id
            ),
            pointer_schema_version=2,
        ).to_json_bytes()
    )
    spec["baseline"]["catalog_sha256"] = hashlib.sha256(tampered).hexdigest()
    spec_path.write_bytes(canonical_json_bytes(spec))
    with pytest.raises(IbkrGenerationError, match="lacks one unique exact match"):
        build_generation(spec_path)


def test_flex_transport_is_injected_bounded_and_token_safe() -> None:
    synthetic_auth_value = "SYNTHETIC-AUTH-VALUE"
    responses = [
        b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>REF</ReferenceCode></FlexStatementResponse>",
        b"<FlexStatementResponse><Status>Fail</Status><ErrorCode>1019</ErrorCode></FlexStatementResponse>",
        b"<FlexStatementResponse><Status>Fail</Status><ErrorCode>1019</ErrorCode></FlexStatementResponse>",
    ]

    def get(url: str, params: object, headers: object) -> bytes:
        del url, params, headers
        return responses.pop(0)

    waits: list[float] = []
    client = FlexWebServiceClient(
        credential_provider=lambda: synthetic_auth_value,
        http_get=get,
        wait=waits.append,
        user_agent="quant-engine-synthetic-test",
    )
    with pytest.raises(FlexValidationError) as error:
        client.fetch_report("123", max_get_attempts=2)
    assert synthetic_auth_value not in str(error.value)
    assert synthetic_auth_value not in repr(client)
    assert not responses
    assert waits == [20.0, 40.0]


def test_flex_transport_polling_backoff_is_bounded() -> None:
    responses = [
        b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>REF</ReferenceCode></FlexStatementResponse>",
        *[
            b"<FlexStatementResponse><Status>Fail</Status><ErrorCode>1019</ErrorCode></FlexStatementResponse>"
            for _ in range(9)
        ],
    ]

    def get(url: str, params: object, headers: object) -> bytes:
        del url, params, headers
        return responses.pop(0)

    waits: list[float] = []
    client = FlexWebServiceClient(
        credential_provider=lambda: "SYNTHETIC-AUTH-VALUE",
        http_get=get,
        wait=waits.append,
        user_agent="quant-engine-synthetic-test",
    )
    with pytest.raises(FlexValidationError, match="did not complete in bounds"):
        client.fetch_report("123", max_get_attempts=9)
    assert waits == [20.0, 40.0, 80.0, 120.0, 120.0, 120.0, 120.0, 120.0, 120.0]
    assert not responses


def test_tws_boundary_reconciles_without_order_surface() -> None:
    snapshot = TwsSnapshot(
        observed_at=datetime(2026, 1, 8, 20, tzinfo=timezone.utc),
        raw_account_ids=("SYNTH-RAW",),
        positions=(TwsPosition("SYNTH-RAW", "100", Decimal("2"), Decimal("20")),),
        executions=(TwsExecution("SYNTH-RAW", "exec-20260108", "100", Decimal("1")),),
        source_sha256="a" * 64,
    )
    result = reconcile_tws_snapshot(
        snapshot,
        accepted_raw_account_ids=frozenset({"SYNTH-RAW"}),
        flex_execution_ids=frozenset({"exec-20260108"}),
        flex_as_of=date(2026, 1, 8),
    )
    assert result.to_dict()["overlap_status"] == "SAME_DAY_EXECUTION_BOUNDARY"
    assert result.execution_overlap_count == 1
    partial = reconcile_tws_snapshot(
        snapshot,
        accepted_raw_account_ids=frozenset({"SYNTH-RAW", "OTHER"}),
        flex_execution_ids=frozenset(),
        flex_as_of=date(2026, 1, 8),
    )
    assert partial.account_identity_status == "PARTIAL"
    assert partial.overlap_account_count == 1
    assert partial.flex_only_account_count == 1


def test_declared_exclusions_flip_coverage_to_complete_within_boundary(
    tmp_path: Path,
) -> None:
    spec_path = _refreshed_spec(tmp_path)
    _, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
    assert manifest.coverage.known_gaps == ()
    assert "Flex statement account scope" in manifest.coverage.boundary
    assert "dachent/quant_engine #286" in manifest.coverage.boundary
    assert "Order visibility is execution scope" in manifest.coverage.boundary
    assert "owner ruling 2026-08-14" in manifest.coverage.boundary


def test_declared_boundary_publish_succeeds(tmp_path: Path) -> None:
    spec_path = _refreshed_spec(tmp_path)
    output = tmp_path / "ibkr-private-output"
    # First stage to get the generation_id
    staged = stage_generation_candidate(spec_path, output)
    assert staged["coverage_status"] == "COMPLETE_WITHIN_DECLARED_BOUNDARY"
    gen_id = staged["generation_id"]
    # Now publish the same generation
    result = publish_generation_candidate(spec_path, output, gen_id)
    assert result["published"] is True
    assert result["coverage_status"] == "COMPLETE_WITHIN_DECLARED_BOUNDARY"
    assert result["generation_id"] == gen_id
    assert (output / "CURRENT.json").exists()


def test_undeclared_gaps_still_yield_partial_and_publish_rejects(
    tmp_path: Path,
) -> None:
    spec_path = _spec(tmp_path)
    output = tmp_path / "ibkr-private-output"
    staged = stage_generation_candidate(spec_path, output)
    assert staged["coverage_status"] == "PARTIAL"
    # publish_generation_candidate itself rejects PARTIAL
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(spec_path, output, staged["generation_id"])


def test_exclusion_records_land_verbatim_in_manifest(tmp_path: Path) -> None:
    spec_path = _refreshed_spec(tmp_path)
    _, manifest, _ = build_generation(spec_path)
    boundary = manifest.coverage.boundary
    assert "Declared exclusions:" in boundary
    assert "Order visibility is execution scope" in boundary


def test_catalog_bytes_unchanged_with_boundary_declaration(
    tmp_path: Path,
) -> None:
    # Build twice with the refreshed spec and verify catalog bytes match
    spec_path = _refreshed_spec(tmp_path)
    first_catalog, first_manifest, first_bytes = build_generation(spec_path)
    second_catalog, second_manifest, second_bytes = build_generation(spec_path)
    assert first_bytes == second_bytes
    assert first_catalog == second_catalog
    assert first_manifest.generation_id == second_manifest.generation_id


def test_exclusion_counts_appear_in_boundary_when_scope_mismatch(
    tmp_path: Path,
) -> None:
    spec_path = _spec(tmp_path, cash_mismatch=True)
    _, manifest, _ = build_generation(spec_path)
    # Coverage stays PARTIAL because "No TWS snapshot" is not a declared exclusion
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    # But the boundary still records the declared exclusions that matched
    assert "AMBIGUOUS_REPORTED_ACCOUNT" in manifest.coverage.boundary
    assert "1 catalog rows" in manifest.coverage.boundary


def test_native_financing_fields_survive_real_parser_and_generation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "native-leverage.xml"
    path.write_text(
        _xml(
            "SYNTH-RAW",
            date(2026, 1, 3),
            "114",
            cash_rows=(
                '<CashTransaction accountId="SYNTH-RAW" levelOfDetail="DETAIL" '
                'transactionID="paid-interest" dateTime="20260103;120000" '
                'reportDate="20260103" settleDate="20260103" currency="USD" '
                'type="Broker Interest Paid" description="native paid" '
                'amount="-1" fxRateToBase="1" />'
            ),
            change_attributes=(
                'toDate="20260103" startingValue="100" '
                'depositsWithdrawals="0" mtm="15" interest="-1"'
            ),
            native_sections=(
                '<CashReport><CashReportCurrency accountId="SYNTH-RAW" '
                'currency="USD" levelOfDetail="Currency" fromDate="20260103" '
                'toDate="20260103" startingCash="-50" endingCash="-50" '
                'endingSettledCash="-50" brokerInterest="-1" /></CashReport>'
                '<InterestAccruals><InterestAccrualsCurrency accountId="SYNTH-RAW" '
                'currency="USD" fromDate="20260102" toDate="20260103" '
                'startingAccrualBalance="0" interestAccrued="-1" '
                'accrualReversal="1" endingAccrualBalance="0" '
                'fxTranslation="0" /></InterestAccruals>'
                '<TierInterestDetails><TierInterestDetail accountId="SYNTH-RAW" '
                'currency="USD" interestType="Debit Interest" valueDate="20260102" '
                'reportDate="20260103" tierBreak="I" totalInterest="-1" '
                'securitiesInterest="-1" commoditiesInterest="0" ibuklInterest="0" '
                'securitiesPrincipal="-50" commoditiesPrincipal="0" '
                'ibuklPrincipal="0" totalPrincipal="-50" rate="1" '
                'fxRateToBase="1" /></TierInterestDetails>'
            ),
        ),
        encoding="utf-8",
    )

    statement = parse_flex_file(
        path, artifact_id="synthetic/native-leverage.xml"
    ).statements[0]
    assert statement.cash_reports[0].ending_cash == Decimal("-50")
    assert statement.interest_accruals[0].interest_accrued == Decimal("-1")
    assert statement.tier_interest[0].value_date == date(2026, 1, 2)
    assert statement.tier_interest[0].tier_break == "I"
    assert statement.cash_transactions[0].settlement_date == date(2026, 1, 3)
    assert statement.cash_transactions[0].description == "native paid"

    catalog = ibkr_generation._normalize(
        [statement],
        {
            "accounts": [
                {
                    "account_id": "account-ibkr-synthetic",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                }
            ],
            "assignments": [],
        },
        {"SYNTH-RAW": "account-ibkr-synthetic"},
        [],
        frozenset(),
        0,
        None,
    )
    tier = next(
        row
        for row in catalog["financing_cost_observations"]
        if row["measurement_basis"] == "VALUE_DATE_INTEREST_DETAIL"
    )
    assert tier["amount"] == {"currency": "USD", "status": "AVAILABLE", "value": "1"}
    assert tier["source_amount"] == {
        "currency": "USD",
        "status": "AVAILABLE",
        "value": "-1",
    }
    assert tier["value_date"] == "2026-01-02"
    assert tier["accounting_date"] == "2026-01-03"
    paid = next(
        row
        for row in catalog["financing_cost_observations"]
        if row["measurement_basis"] == "CASH_POSTING"
    )
    assert paid["amount"]["value"] == "1"
    assert paid["source_amount"]["value"] == "-1"
    assert "paid-interest" not in paid["source_record_id"]
    assert hashlib.sha256(b"paid-interest").hexdigest() in paid["source_record_id"]
    assert paid["settlement_date"] == "2026-01-03"
    liability = next(
        row
        for row in catalog["financing_liability_observations"]
        if row["measurement_basis"] == "TRADE_DATE_CASH_BALANCE"
    )
    assert liability["amount"]["value"] == "-50"
    assert not any(
        row["amount"]["status"] == "AVAILABLE"
        and row["measurement_basis"] == "BORROWED_PRINCIPAL"
        for row in catalog["financing_liability_observations"]
    )
    exposure = next(
        row
        for row in catalog["leverage_exposure_observations"]
        if row["measurement_basis"] == "GROSS_POSITION_MARKET_VALUE"
    )
    assert exposure["amount"]["value"] == "20"
    assert catalog["change_in_nav_observations"][0]["components"][-1] == {
        "source_component_key": "mtm",
        "value": "15",
    }


def test_native_tier_rows_preserve_labels_and_allocation_discriminators(
    tmp_path: Path,
) -> None:
    path = tmp_path / "native-tier-views.xml"
    path.write_text(
        _xml(
            "SYNTH-RAW",
            date(2026, 1, 3),
            "114",
            native_sections=(
                "<TierInterestDetails>"
                '<TierInterestDetail accountId="SYNTH-RAW" currency="USD" '
                'interestType="Debit Interest" valueDate="20260102" '
                'reportDate="20260103" tierBreak="I" balanceThreshold="-50" '
                'rate="1" securitiesPrincipal="-50" securitiesInterest="-1" '
                'commoditiesPrincipal="0" commoditiesInterest="0" '
                'ibuklPrincipal="0" ibuklInterest="0" totalPrincipal="-50" '
                'totalInterest="-1" code="SEC" fromAcct="ALLOC-A" '
                'toAcct="ALLOC-B" />'
                '<TierInterestDetail accountId="SYNTH-RAW" currency="USD" '
                'interestType="Debit Interest" valueDate="20260102" '
                'reportDate="20260103" tierBreak="I" balanceThreshold="-40" '
                'rate="2" securitiesPrincipal="-40" securitiesInterest="-1" '
                'commoditiesPrincipal="0" commoditiesInterest="0" '
                'ibuklPrincipal="0" ibuklInterest="0" totalPrincipal="-40" '
                'totalInterest="-1" code="COM" fromAcct="ALLOC-C" '
                'toAcct="ALLOC-D" />'
                "</TierInterestDetails>"
            ),
        ),
        encoding="utf-8",
    )
    statement = parse_flex_file(
        path, artifact_id="synthetic/native-tier-views.xml"
    ).statements[0]
    assert [tier.tier_break for tier in statement.tier_interest] == ["I", "I"]

    catalog = ibkr_generation._normalize(
        [statement],
        {
            "accounts": [
                {
                    "account_id": "account-ibkr-synthetic",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                }
            ],
            "assignments": [],
        },
        {"SYNTH-RAW": "account-ibkr-synthetic"},
        [],
        frozenset(),
        0,
        None,
    )
    rows = [
        row
        for row in catalog["financing_cost_observations"]
        if row["measurement_basis"] == "VALUE_DATE_INTEREST_DETAIL"
    ]
    assert len(rows) == 2
    assert len({row["record_id"] for row in rows}) == 2
    assert {row["balance_threshold"] for row in rows} == {"-50", "-40"}
    assert {row["rate"] for row in rows} == {"1", "2"}
    assert all(row["allocation_scope"] == "HASHED_NATIVE_ACCOUNTS" for row in rows)
    assert all("ALLOC-" not in json.dumps(row) for row in rows)


def test_native_present_malformed_numeric_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "malformed-native-leverage.xml"
    path.write_text(
        _xml(
            "SYNTH-RAW",
            date(2026, 1, 3),
            "114",
            native_sections=(
                '<TierInterestDetails><TierInterestDetail accountId="SYNTH-RAW" '
                'currency="USD" interestType="Debit Interest" valueDate="20260102" '
                'reportDate="20260103" totalInterest="NaN" /></TierInterestDetails>'
            ),
        ),
        encoding="utf-8",
    )
    with pytest.raises(FlexValidationError, match="must be finite"):
        parse_flex_file(path, artifact_id="synthetic/malformed-native-leverage.xml")


def _topology_diff_spec(tmp_path: Path) -> Path:
    """Spec where Flex crosswalk has SYNTH-RAW but TWS managed=SYNTH-OTHER."""
    spec_path = _refreshed_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    source_root = Path(spec["roots"]["legacy"])

    snapshot = {
        "account_summaries": [
            {
                "account": "SYNTH-RAW",
                "currency": "BASE",
                "request_id": "1",
                "tag": "NetLiquidation",
                "value": "108",
            }
        ],
        "captured_at_utc": "2026-01-09T20:00:00Z",
        "connection": {"connected": True},
        "current_day_executions": [],
        "errors": [
            {
                "advanced_order_reject_json": "",
                "error_code": 2104,
                "message": "SYNTHETIC INFORMATIONAL STATUS",
                "request_id": "-1",
            }
        ],
        "managed_accounts": ["SYNTH-OTHER"],
        "open_orders": [],
        "order_statuses": [],
        "positions": [
            {
                "account": "SYNTH-OTHER",
                "average_cost": "10",
                "conid": "100",
                "currency": "USD",
                "exchange": "SYNTH",
                "expiry": "",
                "local_symbol": "SYNTH",
                "multiplier": "",
                "primary_exchange": "SYNTH",
                "quantity": "2",
                "security_type": "STK",
                "symbol": "SYNTH",
                "trading_class": "SYNTH",
            }
        ],
        "request_results": [
            {"completed": True, "name": name}
            for name in (
                "account_summary",
                "all_api_open_orders",
                "current_day_executions",
                "positions",
            )
        ],
        "run_id": "tws-synthetic-topology-diff",
        "schema_version": 1,
    }
    snapshot_path = source_root / "tws-snapshot-topology-diff.json"
    snapshot_path.write_bytes(canonical_json_bytes(snapshot))
    snapshot_bytes = snapshot_path.read_bytes()

    for source in list(spec["sources"]):
        if source["role"] == "TWS_CURRENT_SNAPSHOT":
            source["relative_path"] = snapshot_path.name
            source["expected_sha256"] = hashlib.sha256(snapshot_bytes).hexdigest()
            source["expected_size_bytes"] = len(snapshot_bytes)

    out = tmp_path / "ibkr-topology-diff-spec.json"
    out.write_bytes(canonical_json_bytes(spec))
    return out


def test_topology_atoms_block_completion_and_name_account(
    tmp_path: Path,
) -> None:
    spec_path = _topology_diff_spec(tmp_path)
    catalog, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest.coverage.known_gaps)
    # flex_only = normal under Flex authority — NO atom emitted
    assert "account_topology:flex_only:" not in gaps_text
    # snapshot_only = gap — atom emitted
    assert "account_topology:snapshot_only:" in gaps_text
    assert "a821e0b93e7a426e" in gaps_text  # hash(SYNTH-OTHER)[:16]
    # unmapped TWS facts from non-crosswalk account → per-account atom
    assert "unmapped_tws_position:a821e0b93e7a426e" in gaps_text
    # Topology atoms must NOT appear in the declared-exclusion boundary
    assert "account_topology" not in manifest.coverage.boundary
    assert "unmapped_tws_value" not in manifest.coverage.boundary
    # Publish must reject
    output = tmp_path / "ibkr-private-output"
    staged = stage_generation_candidate(spec_path, output)
    assert staged["coverage_status"] == "PARTIAL"
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(spec_path, output, staged["generation_id"])


def test_flex_authority_no_flex_only_atoms(tmp_path: Path) -> None:
    """flex_only = normal under Flex authority; no topology atom emitted."""
    spec_path = _refreshed_spec(tmp_path)
    _, manifest, _ = build_generation(spec_path)
    gaps_text = " ".join(manifest.coverage.known_gaps)
    assert "account_topology:flex_only:" not in gaps_text
    assert "account_topology:snapshot_only:" not in gaps_text
    assert manifest.coverage.status is CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY


def test_unauthorized_unmapped_atom_blocks_completion(
    tmp_path: Path,
) -> None:
    """An unmapped_tws_position atom for a non-authorized account stays PARTIAL."""
    spec_path = _topology_diff_spec(tmp_path)
    _, manifest, _ = build_generation(spec_path)
    gaps = set(manifest.coverage.known_gaps)
    # The unmapped atom for SYNTH-OTHER (a821e0b93e7a426e) is NOT the
    # authorized label (086e03b607cedf48) → undeclared → PARTIAL
    assert "unmapped_tws_position:a821e0b93e7a426e" in gaps
    assert "086e03b607cedf48" not in manifest.coverage.boundary
    assert (
        gaps
        - {
            "unmapped_tws_position:a821e0b93e7a426e",
            "account_topology:snapshot_only:a821e0b93e7a426e",
            "Zero API order rows do not prove complete order visibility",
        }
        == set()
    )
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    output = tmp_path / "ibkr-private-output"
    staged = stage_generation_candidate(spec_path, output)
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(spec_path, output, staged["generation_id"])


def _declared_account_spec(tmp_path: Path) -> Path:
    """Spec with SYNTH-RAW via NAV + SYNTH-DECLARED via zero-activity
    attestation sharing the same internal account (Flex label alias pattern)."""
    source_root = tmp_path / "declared-evidence"
    source_root.mkdir()
    nav_by_date: dict[date, str] = {}
    sources: list[dict[str, object]] = []
    for index in range(8):
        observed = date(2026, 1, index + 1)
        nav = str(100 + index)
        nav_by_date[observed] = nav
        path = source_root / f"flex-{index}.xml"
        path.write_text(
            _xml("SYNTH-RAW", observed, nav),
            encoding="utf-8",
        )
        payload = path.read_bytes()
        sources.append(
            {
                "artifact_id": f"private/flex-{index}.xml",
                "as_of_date": observed.isoformat(),
                "expected_sha256": hashlib.sha256(payload).hexdigest(),
                "expected_size_bytes": len(payload),
                "relative_path": path.name,
                "role": "PRIMARY_FLEX_ACTIVITY",
                "root_id": "legacy",
                "schema_name": "activity-flex",
                "schema_version": "3",
            }
        )
    for index in range(18):
        path = source_root / f"secondary-{index}.txt"
        path.write_text(f"SYNTHETIC {index}\n", encoding="utf-8")
        payload = path.read_bytes()
        sources.append(
            {
                "artifact_id": f"private/secondary-{index}.txt",
                "as_of_date": "2026-01-08",
                "expected_sha256": hashlib.sha256(payload).hexdigest(),
                "expected_size_bytes": len(payload),
                "relative_path": path.name,
                "role": "SECONDARY_RECONCILIATION",
                "root_id": "legacy",
                "schema_name": "synthetic-secondary",
                "schema_version": "1",
            }
        )
    # Refresh Flex
    refresh_path = source_root / "flex-refresh.xml"
    refresh_path.write_text(
        _xml("SYNTH-RAW", date(2026, 1, 8), "107"),
        encoding="utf-8",
    )
    refresh_bytes = refresh_path.read_bytes()
    sources.append(
        {
            "artifact_id": "private/flex-refresh.xml",
            "as_of_date": "2026-01-08",
            "expected_sha256": hashlib.sha256(refresh_bytes).hexdigest(),
            "expected_size_bytes": len(refresh_bytes),
            "relative_path": refresh_path.name,
            "role": "REFRESH_FLEX_ACTIVITY",
            "root_id": "legacy",
            "schema_name": "activity-flex",
            "schema_version": "3",
        }
    )
    # TWS snapshot with both SYNTH-RAW and SYNTH-DECLARED
    snapshot = {
        "account_summaries": [
            {
                "account": "SYNTH-RAW",
                "currency": "BASE",
                "request_id": "1",
                "tag": "NetLiquidation",
                "value": "108",
            },
            {
                "account": "SYNTH-DECLARED",
                "currency": "BASE",
                "request_id": "2",
                "tag": "NetLiquidation",
                "value": "0",
            },
        ],
        "captured_at_utc": "2026-01-09T20:00:00Z",
        "connection": {"connected": True},
        "current_day_executions": [],
        "errors": [
            {
                "advanced_order_reject_json": "",
                "error_code": 2104,
                "message": "SYNTHETIC INFORMATIONAL STATUS",
                "request_id": "-1",
            }
        ],
        "managed_accounts": ["SYNTH-RAW", "SYNTH-DECLARED"],
        "open_orders": [],
        "order_statuses": [],
        "positions": [
            {
                "account": "SYNTH-RAW",
                "average_cost": "10",
                "conid": "100",
                "currency": "USD",
                "exchange": "SYNTH",
                "expiry": "",
                "local_symbol": "SYNTH",
                "multiplier": "",
                "primary_exchange": "SYNTH",
                "quantity": "2",
                "security_type": "STK",
                "symbol": "SYNTH",
                "trading_class": "SYNTH",
            }
        ],
        "request_results": [
            {"completed": True, "name": name}
            for name in (
                "account_summary",
                "all_api_open_orders",
                "current_day_executions",
                "positions",
            )
        ],
        "run_id": "tws-synthetic-declared",
        "schema_version": 1,
    }
    snapshot_path = source_root / "tws-snapshot-declared.json"
    snapshot_path.write_bytes(canonical_json_bytes(snapshot))
    snapshot_bytes = snapshot_path.read_bytes()
    sources.append(
        {
            "artifact_id": "private/tws-snapshot-declared.json",
            "as_of_date": "2026-01-09",
            "expected_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
            "expected_size_bytes": len(snapshot_bytes),
            "relative_path": snapshot_path.name,
            "role": "TWS_CURRENT_SNAPSHOT",
            "root_id": "legacy",
            "schema_name": "ibkr-tws-read-snapshot",
            "schema_version": "1",
        }
    )

    baseline_root, generation_id, catalog_hash = _published_baseline(
        tmp_path, nav_by_date
    )
    spec = {
        "as_of_date": "2026-01-09",
        "baseline": {
            "catalog_sha256": catalog_hash,
            "generation_id": generation_id,
            "root": str(baseline_root.resolve()),
        },
        "declared_zero_activity_accounts": [
            {
                "raw_account_id": "SYNTH-DECLARED",
                "internal_account_id": "account-ibkr-synthetic",
                "provenance": "owner attestation 2026-08-14, issue #286",
            }
        ],
        "minimum_crosswalk_overlap": 2,
        "roots": {"legacy": str(source_root.resolve())},
        "schema_version": 3,
        "sources": sources,
    }
    out = tmp_path / "ibkr-declared-account-spec.json"
    out.write_bytes(canonical_json_bytes(spec))
    return out


def test_declared_zero_activity_completes_boundary(tmp_path: Path) -> None:
    spec_path = _declared_account_spec(tmp_path)
    _, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
    assert manifest.coverage.known_gaps == ()
    boundary = manifest.coverage.boundary
    assert "Zero-activity accounts:" in boundary
    assert "declared-zero-activity:" in boundary
    assert "a132adbd6d682a5f" in boundary
    assert "owner attestation 2026-08-14" in boundary
    output = tmp_path / "ibkr-private-output"
    staged = stage_generation_candidate(spec_path, output)
    assert staged["coverage_status"] == "COMPLETE_WITHIN_DECLARED_BOUNDARY"
    result = publish_generation_candidate(spec_path, output, staged["generation_id"])
    assert result["published"] is True


def test_without_declaration_atoms_return(tmp_path: Path) -> None:
    """Same topology as _declared_account_spec but without the attestation.
    SYNTH-DECLARED is TWS-managed but not crosswalk-mapped → named atoms."""
    spec_path = _declared_account_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    del spec["declared_zero_activity_accounts"]
    spec["schema_version"] = 2
    stripped = tmp_path / "ibkr-stripped-spec.json"
    stripped.write_bytes(canonical_json_bytes(spec))
    _, manifest, _ = build_generation(stripped)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest.coverage.known_gaps)
    assert "account_topology:snapshot_only:" in gaps_text
    assert "a132adbd6d682a5f" in gaps_text
    output = tmp_path / "ibkr-private-output"
    staged = stage_generation_candidate(stripped, output)
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(stripped, output, staged["generation_id"])


def _undeclared_spec(tmp_path: Path) -> tuple[Path, dict[str, Any], list[str]]:
    """The declared-account topology with no zero-activity attestation: named atoms."""
    spec_path = _declared_account_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["declared_zero_activity_accounts"] = []
    spec_path.write_bytes(canonical_json_bytes(spec))
    _, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    general = [
        gap
        for gap in manifest.coverage.known_gaps
        if gap.startswith(("account_topology:", "unmapped_tws_value:"))
    ]
    assert general
    return spec_path, spec, general


def test_declared_general_exclusions_complete_the_boundary(tmp_path: Path) -> None:
    spec_path, spec, general = _undeclared_spec(tmp_path)
    spec["declared_general_exclusions"] = [
        {"gap": gap, "provenance": "owner ruling 2026-10-16, GENERAL history"}
        for gap in general
    ]
    declared = tmp_path / "ibkr-general-spec.json"
    declared.write_bytes(canonical_json_bytes(spec))
    _, manifest, _ = build_generation(declared)
    assert manifest.coverage.status is CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
    assert manifest.coverage.known_gaps == ()
    boundary = manifest.coverage.boundary
    assert "General history outside the strategy perimeter" in boundary
    assert "owner ruling 2026-10-16" in boundary
    for gap in general:
        assert gap in boundary
    output = tmp_path / "ibkr-general-output"
    staged = stage_generation_candidate(declared, output)
    assert staged["coverage_status"] == "COMPLETE_WITHIN_DECLARED_BOUNDARY"
    assert publish_generation_candidate(declared, output, staged["generation_id"])[
        "published"
    ]


def test_declared_general_exclusion_covers_only_the_gap_it_names(
    tmp_path: Path,
) -> None:
    _, spec, general = _undeclared_spec(tmp_path)
    assert len(general) > 1
    spec["declared_general_exclusions"] = [
        {"gap": general[0], "provenance": "owner ruling 2026-10-16"}
    ]
    partial = tmp_path / "ibkr-general-partial-spec.json"
    partial.write_bytes(canonical_json_bytes(spec))
    _, manifest, _ = build_generation(partial)
    assert manifest.coverage.status is CoverageStatus.PARTIAL


def test_declared_general_exclusion_that_matches_no_gap_is_refused(
    tmp_path: Path,
) -> None:
    _, spec, general = _undeclared_spec(tmp_path)
    spec["declared_general_exclusions"] = [
        {"gap": gap, "provenance": "owner ruling 2026-10-16"} for gap in general
    ] + [{"gap": "unmapped_tws_value:0000000000000000", "provenance": "stale"}]
    stale = tmp_path / "ibkr-general-stale-spec.json"
    stale.write_bytes(canonical_json_bytes(spec))
    with pytest.raises(IbkrGenerationError, match="matches no observed gap"):
        build_generation(stale)


def test_declared_general_exclusion_is_limited_to_authorized_gap_classes(
    tmp_path: Path,
) -> None:
    _, spec, _ = _undeclared_spec(tmp_path)
    for atom in (
        "declared_zero_activity_abuse:tws_position:0123456789abcdef",
        "Zero API order rows do not prove complete order visibility",
    ):
        spec["declared_general_exclusions"] = [
            {"gap": atom, "provenance": "owner ruling 2026-10-16"}
        ]
        refused = tmp_path / "ibkr-general-class-spec.json"
        refused.write_bytes(canonical_json_bytes(spec))
        with pytest.raises(IbkrGenerationError, match="authorized gap class"):
            build_generation(refused)


def test_declared_general_exclusions_must_be_unique_and_strict(
    tmp_path: Path,
) -> None:
    _, spec, general = _undeclared_spec(tmp_path)
    row = {"gap": general[0], "provenance": "owner ruling 2026-10-16"}
    spec["declared_general_exclusions"] = [row, dict(row)]
    duplicate = tmp_path / "ibkr-general-duplicate-spec.json"
    duplicate.write_bytes(canonical_json_bytes(spec))
    with pytest.raises(IbkrGenerationError, match="must be unique"):
        build_generation(duplicate)
    spec["declared_general_exclusions"] = [{**row, "pattern": "*"}]
    extra = tmp_path / "ibkr-general-extra-spec.json"
    extra.write_bytes(canonical_json_bytes(spec))
    with pytest.raises(IbkrGenerationError, match="keys differ"):
        build_generation(extra)


def test_unknown_account_yields_named_atom(tmp_path: Path) -> None:
    """A sixth unknown TWS account → named masked atom, PARTIAL."""
    spec_path = _declared_account_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    # Add an unknown account to TWS managed accounts
    source_root = Path(spec["roots"]["legacy"])
    for src in spec["sources"]:
        if src["role"] == "TWS_CURRENT_SNAPSHOT":
            snap_path = source_root / src["relative_path"]
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            snap["managed_accounts"] = ["SYNTH-RAW", "SYNTH-DECLARED", "SYNTH-UNKNOWN"]
            snap["positions"].append(
                {
                    "account": "SYNTH-UNKNOWN",
                    "average_cost": "1",
                    "conid": "200",
                    "currency": "USD",
                    "exchange": "SYNTH",
                    "expiry": "",
                    "local_symbol": "UNK",
                    "multiplier": "",
                    "primary_exchange": "SYNTH",
                    "quantity": "1",
                    "security_type": "STK",
                    "symbol": "UNK",
                    "trading_class": "SYNTH",
                }
            )
            snap_path.write_bytes(canonical_json_bytes(snap))
            snap_bytes = snap_path.read_bytes()
            src["expected_sha256"] = hashlib.sha256(snap_bytes).hexdigest()
            src["expected_size_bytes"] = len(snap_bytes)
    modified = tmp_path / "ibkr-unknown-spec.json"
    modified.write_bytes(canonical_json_bytes(spec))
    _, manifest, _ = build_generation(modified)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest.coverage.known_gaps)
    assert "account_topology:snapshot_only:" in gaps_text
    unknown_hash = hashlib.sha256(b"SYNTH-UNKNOWN").hexdigest()[:16]
    assert unknown_hash in gaps_text


def test_zero_activity_abuse_tws_position_fails(tmp_path: Path) -> None:
    """Declared zero-activity account with a TWS position → abuse atom, PARTIAL."""
    spec_path = _declared_account_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    source_root = Path(spec["roots"]["legacy"])
    for src in spec["sources"]:
        if src["role"] == "TWS_CURRENT_SNAPSHOT":
            snap_path = source_root / src["relative_path"]
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            snap["positions"].append(
                {
                    "account": "SYNTH-DECLARED",
                    "average_cost": "5",
                    "conid": "300",
                    "currency": "USD",
                    "exchange": "SYNTH",
                    "expiry": "",
                    "local_symbol": "ABUSE",
                    "multiplier": "",
                    "primary_exchange": "SYNTH",
                    "quantity": "10",
                    "security_type": "STK",
                    "symbol": "ABUSE",
                    "trading_class": "SYNTH",
                }
            )
            snap_path.write_bytes(canonical_json_bytes(snap))
            snap_bytes = snap_path.read_bytes()
            src["expected_sha256"] = hashlib.sha256(snap_bytes).hexdigest()
            src["expected_size_bytes"] = len(snap_bytes)
    abuse_spec = tmp_path / "ibkr-abuse-spec.json"
    abuse_spec.write_bytes(canonical_json_bytes(spec))
    _, manifest, _ = build_generation(abuse_spec)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest.coverage.known_gaps)
    assert "declared_zero_activity_abuse:tws_position:" in gaps_text
    assert "a132adbd6d682a5f" in gaps_text


def _abuse_spec_with_snapshot_mutation(tmp_path: Path, mutate) -> Path:
    """Return a spec whose TWS snapshot was mutated in place by mutate(snap)."""
    spec_path = _declared_account_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    source_root = Path(spec["roots"]["legacy"])
    for src in spec["sources"]:
        if src["role"] == "TWS_CURRENT_SNAPSHOT":
            snap_path = source_root / src["relative_path"]
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            mutate(snap)
            snap_path.write_bytes(canonical_json_bytes(snap))
            snap_bytes = snap_path.read_bytes()
            src["expected_sha256"] = hashlib.sha256(snap_bytes).hexdigest()
            src["expected_size_bytes"] = len(snap_bytes)
    abuse_spec = tmp_path / "ibkr-abuse-spec.json"
    abuse_spec.write_bytes(canonical_json_bytes(spec))
    return abuse_spec


def test_zero_activity_abuse_nonzero_tws_value_fails(tmp_path: Path) -> None:
    """Declared zero-activity account with a NONZERO TWS value → PARTIAL."""

    def add_value(snap):
        snap["account_summaries"].append(
            {
                "account": "SYNTH-DECLARED",
                "currency": "USD",
                "request_id": "99",
                "tag": "NetLiquidation",
                "value": "0.01",
            }
        )

    _, manifest, _ = build_generation(
        _abuse_spec_with_snapshot_mutation(tmp_path, add_value)
    )
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest.coverage.known_gaps)
    assert "declared_zero_activity_abuse:tws_value:" in gaps_text


def test_zero_activity_abuse_tws_execution_fails(tmp_path: Path) -> None:
    """Declared zero-activity account with a TWS execution → PARTIAL."""

    def add_execution(snap):
        snap["current_day_executions"].append(
            {
                "account": "SYNTH-DECLARED",
                "conid": "300",
                "execution_id": "exec-abuse-001",
                "quantity": "1",
            }
        )

    _, manifest, _ = build_generation(
        _abuse_spec_with_snapshot_mutation(tmp_path, add_execution)
    )
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest.coverage.known_gaps)
    assert "declared_zero_activity_abuse:tws_execution:" in gaps_text


def test_removal_order_visibility_exclusion_yields_partial(
    tmp_path: Path,
) -> None:
    """Order visibility exclusion absent with an undeclared snapshot_only atom.
    The order gap IS declared-excluded but the snapshot_only atom is not."""
    spec_path = _topology_diff_spec(tmp_path)
    _, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps = set(manifest.coverage.known_gaps)
    assert "account_topology:snapshot_only:a821e0b93e7a426e" in gaps
    assert "Order visibility is execution scope" in manifest.coverage.boundary
    output = tmp_path / "ibkr-private-output"
    staged = stage_generation_candidate(spec_path, output)
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(spec_path, output, staged["generation_id"])


def test_removal_cross_account_exclusion_yields_partial(
    tmp_path: Path,
) -> None:
    """Cross-account-rows exclusion present but no-TWS-snapshot gap undeclared."""
    spec_path = _spec(tmp_path, cash_mismatch=True)
    _, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps = set(manifest.coverage.known_gaps)
    assert "No separately authorized TWS snapshot was supplied" in gaps
    assert "AMBIGUOUS_REPORTED_ACCOUNT" in manifest.coverage.boundary
    output = tmp_path / "ibkr-private-output"
    staged = stage_generation_candidate(spec_path, output)
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(spec_path, output, staged["generation_id"])


def test_alteration_label_atom_exclusion_yields_partial(
    tmp_path: Path,
) -> None:
    """unmapped_tws_position atom with non-authorized hash → exclusion absent → PARTIAL."""
    spec_path = _topology_diff_spec(tmp_path)
    _, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps = set(manifest.coverage.known_gaps)
    assert "unmapped_tws_position:a821e0b93e7a426e" in gaps
    assert "086e03b607cedf48" not in manifest.coverage.boundary
    output = tmp_path / "ibkr-private-output"
    staged = stage_generation_candidate(spec_path, output)
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(spec_path, output, staged["generation_id"])


# ── Isolation tests: monkeypatch proves each exclusion branch is load-bearing ──


def _refreshed_cash_mismatch_spec(tmp_path: Path) -> Path:
    """Like _refreshed_spec but with cash_mismatch and no confounding gap."""
    source_root = tmp_path / "rcm-evidence"
    source_root.mkdir()
    nav_by_date: dict[date, str] = {}
    sources: list[dict[str, object]] = []
    for index in range(8):
        observed = date(2026, 1, index + 1)
        nav = str(100 + index)
        nav_by_date[observed] = nav
        path = source_root / f"flex-{index}.xml"
        path.write_text(
            _xml(
                "SYNTH-RAW",
                observed,
                nav,
                cash_account="SYNTH-OTHER" if index == 0 else None,
            ),
            encoding="utf-8",
        )
        payload = path.read_bytes()
        sources.append(
            {
                "artifact_id": f"private/flex-{index}.xml",
                "as_of_date": observed.isoformat(),
                "expected_sha256": hashlib.sha256(payload).hexdigest(),
                "expected_size_bytes": len(payload),
                "relative_path": path.name,
                "role": "PRIMARY_FLEX_ACTIVITY",
                "root_id": "legacy",
                "schema_name": "activity-flex",
                "schema_version": "3",
            }
        )
    for index in range(18):
        path = source_root / f"secondary-{index}.txt"
        path.write_text(f"SYNTHETIC {index}\n", encoding="utf-8")
        payload = path.read_bytes()
        sources.append(
            {
                "artifact_id": f"private/secondary-{index}.txt",
                "as_of_date": "2026-01-08",
                "expected_sha256": hashlib.sha256(payload).hexdigest(),
                "expected_size_bytes": len(payload),
                "relative_path": path.name,
                "role": "SECONDARY_RECONCILIATION",
                "root_id": "legacy",
                "schema_name": "synthetic-secondary",
                "schema_version": "1",
            }
        )
    refresh_path = source_root / "flex-refresh.xml"
    refresh_path.write_text(
        _xml("SYNTH-RAW", date(2026, 1, 8), "107"),
        encoding="utf-8",
    )
    refresh_bytes = refresh_path.read_bytes()
    sources.append(
        {
            "artifact_id": "private/flex-refresh.xml",
            "as_of_date": "2026-01-08",
            "expected_sha256": hashlib.sha256(refresh_bytes).hexdigest(),
            "expected_size_bytes": len(refresh_bytes),
            "relative_path": refresh_path.name,
            "role": "REFRESH_FLEX_ACTIVITY",
            "root_id": "legacy",
            "schema_name": "activity-flex",
            "schema_version": "3",
        }
    )
    snapshot = {
        "account_summaries": [],
        "captured_at_utc": "2026-01-09T20:00:00Z",
        "connection": {"connected": True},
        "current_day_executions": [],
        "errors": [{"error_code": 2104, "message": "OK", "request_id": "-1"}],
        "managed_accounts": ["SYNTH-RAW"],
        "open_orders": [{"order_id": 1}],
        "order_statuses": [],
        "positions": [],
        "request_results": [
            {"completed": True, "name": name}
            for name in (
                "account_summary",
                "all_api_open_orders",
                "current_day_executions",
                "positions",
            )
        ],
        "run_id": "rcm",
        "schema_version": 1,
    }
    snapshot_path = source_root / "tws-snapshot.json"
    snapshot_path.write_bytes(canonical_json_bytes(snapshot))
    snapshot_bytes = snapshot_path.read_bytes()
    sources.append(
        {
            "artifact_id": "private/tws-snapshot.json",
            "as_of_date": "2026-01-09",
            "expected_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
            "expected_size_bytes": len(snapshot_bytes),
            "relative_path": snapshot_path.name,
            "role": "TWS_CURRENT_SNAPSHOT",
            "root_id": "legacy",
            "schema_name": "ibkr-tws-read-snapshot",
            "schema_version": "1",
        }
    )
    baseline_root, generation_id, catalog_hash = _published_baseline(
        tmp_path, nav_by_date
    )
    spec = {
        "as_of_date": "2026-01-09",
        "baseline": {
            "catalog_sha256": catalog_hash,
            "generation_id": generation_id,
            "root": str(baseline_root.resolve()),
        },
        "minimum_crosswalk_overlap": 2,
        "roots": {"legacy": str(source_root.resolve())},
        "schema_version": 2,
        "sources": sources,
    }
    out = tmp_path / "rcm-spec.json"
    out.write_bytes(canonical_json_bytes(spec))
    return out


def test_isolation_order_visibility_exclusion(monkeypatch, tmp_path: Path) -> None:
    """Monkeypatch-out the order-visibility exclusion → PARTIAL."""
    spec_path = _declared_account_spec(tmp_path)
    # Unpatched: COMPLETE
    _, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
    assert "Order visibility is execution scope" in manifest.coverage.boundary

    # Patch: drop order-visibility only
    original = declared_exclusion

    def patched(gap: str, scope_count: int):
        if gap == "Zero API order rows do not prove complete order visibility":
            return None
        return original(gap, scope_count)

    monkeypatch.setattr("quant_engine.ibkr.generation.declared_exclusion", patched)
    _, manifest2, _ = build_generation(spec_path)
    assert manifest2.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest2.coverage.known_gaps)
    assert "Zero API order rows" in gaps_text
    output = tmp_path / "ibkr-iso-output"
    staged = stage_generation_candidate(spec_path, output)
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(spec_path, output, staged["generation_id"])


def test_isolation_label_atom_exclusion(monkeypatch, tmp_path: Path) -> None:
    """Synthetic non-authorized unmapped atom → PARTIAL; patch → COMPLETE."""
    spec_path = _declared_account_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    source_root = Path(spec["roots"]["legacy"])
    for src in spec["sources"]:
        if src["role"] == "TWS_CURRENT_SNAPSHOT":
            snap_path = source_root / src["relative_path"]
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            snap["account_summaries"].append(
                {
                    "account": "SYNTH-LABEL",
                    "currency": "BASE",
                    "request_id": "99",
                    "tag": "NetLiquidation",
                    "value": "0",
                }
            )
            snap_path.write_bytes(canonical_json_bytes(snap))
            snap_bytes = snap_path.read_bytes()
            src["expected_sha256"] = hashlib.sha256(snap_bytes).hexdigest()
            src["expected_size_bytes"] = len(snap_bytes)
    label_spec = tmp_path / "label-spec.json"
    label_spec.write_bytes(canonical_json_bytes(spec))

    # Unpatched: unmapped_tws_value for SYNTH-LABEL is undeclared → PARTIAL
    _, manifest, _ = build_generation(label_spec)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest.coverage.known_gaps)
    assert "unmapped_tws_value:5b0de93d9bbc36a0" in gaps_text

    # Patch: also exclude the synthetic label hash
    original = declared_exclusion

    def patched(gap: str, scope_count: int):
        if gap == "unmapped_tws_value:5b0de93d9bbc36a0":
            return "Synthetic label (5b0de93d9bbc36a0): test exclusion"
        return original(gap, scope_count)

    monkeypatch.setattr("quant_engine.ibkr.generation.declared_exclusion", patched)
    _, manifest2, _ = build_generation(label_spec)
    assert manifest2.coverage.status is CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY


def test_isolation_cross_account_exclusion(monkeypatch, tmp_path: Path) -> None:
    """Monkeypatch-out the ambiguous-scope exclusion → PARTIAL."""
    spec_path = _refreshed_cash_mismatch_spec(tmp_path)
    # Unpatched: ambiguous-scope gap is declared → COMPLETE
    _, manifest, _ = build_generation(spec_path)
    assert manifest.coverage.status is CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
    assert "AMBIGUOUS_REPORTED_ACCOUNT" in manifest.coverage.boundary

    # Patch: drop ambiguous-scope branch
    original = declared_exclusion

    def patched(gap: str, scope_count: int):
        if "ambiguous provider-reported account scope" in gap:
            return None
        return original(gap, scope_count)

    monkeypatch.setattr("quant_engine.ibkr.generation.declared_exclusion", patched)
    _, manifest2, _ = build_generation(spec_path)
    assert manifest2.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest2.coverage.known_gaps)
    assert "ambiguous provider-reported account scope" in gaps_text
    output = tmp_path / "ibkr-iso-output"
    staged = stage_generation_candidate(spec_path, output)
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(spec_path, output, staged["generation_id"])


def test_label_account_position_not_excluded(tmp_path: Path) -> None:
    """Label account's unmapped POSITION atom stays undeclared → PARTIAL."""
    spec_path = _declared_account_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    source_root = Path(spec["roots"]["legacy"])
    # Add a TWS position under the summary-only label account
    for src in spec["sources"]:
        if src["role"] == "TWS_CURRENT_SNAPSHOT":
            snap_path = source_root / src["relative_path"]
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            if "SYNTH-LABEL" not in snap["managed_accounts"]:
                snap["managed_accounts"].append("SYNTH-LABEL")
            snap["account_summaries"].append(
                {
                    "account": "SYNTH-LABEL",
                    "currency": "BASE",
                    "request_id": "99",
                    "tag": "NetLiquidation",
                    "value": "0",
                }
            )
            snap["positions"].append(
                {
                    "account": "SYNTH-LABEL",
                    "average_cost": "5",
                    "conid": "400",
                    "currency": "USD",
                    "exchange": "SYNTH",
                    "expiry": "",
                    "local_symbol": "SYNTH",
                    "multiplier": "",
                    "primary_exchange": "SYNTH",
                    "quantity": "10",
                    "security_type": "STK",
                    "symbol": "SYNTH",
                    "trading_class": "SYNTH",
                }
            )
            snap_path.write_bytes(canonical_json_bytes(snap))
            snap_bytes = snap_path.read_bytes()
            src["expected_sha256"] = hashlib.sha256(snap_bytes).hexdigest()
            src["expected_size_bytes"] = len(snap_bytes)
    label_spec = tmp_path / "label-pos-spec.json"
    label_spec.write_bytes(canonical_json_bytes(spec))
    _, manifest, _ = build_generation(label_spec)
    assert manifest.coverage.status is CoverageStatus.PARTIAL
    gaps_text = " ".join(manifest.coverage.known_gaps)
    assert "unmapped_tws_position:5b0de93d9bbc36a0" in gaps_text
    # The label exclusion covers values only — position atom is undeclared
    assert "086e03b607cedf48" not in manifest.coverage.boundary
    output = tmp_path / "ibkr-label-pos-output"
    staged = stage_generation_candidate(label_spec, output)
    with pytest.raises(PublicationRejectedError, match="coverage is not complete"):
        publish_generation_candidate(label_spec, output, staged["generation_id"])


def test_tws_coverage_partial_after_abuse(tmp_path: Path) -> None:
    """TWS_CURRENT_STATE section status is PARTIAL after abuse atom appended."""
    spec_path = _abuse_spec_with_snapshot_mutation(
        tmp_path,
        lambda snap: snap["positions"].append(
            {
                "account": "SYNTH-DECLARED",
                "average_cost": "5",
                "conid": "300",
                "currency": "USD",
                "exchange": "SYNTH",
                "expiry": "",
                "local_symbol": "ABUSE",
                "multiplier": "",
                "primary_exchange": "SYNTH",
                "quantity": "10",
                "security_type": "STK",
                "symbol": "ABUSE",
                "trading_class": "SYNTH",
            }
        ),
    )
    catalog, manifest, _ = build_generation(spec_path)
    tws_section = next(
        item
        for item in catalog["fact_coverage"]
        if item["fact_type"] == "TWS_CURRENT_STATE"
    )
    assert tws_section["status"] == "PARTIAL"
    assert any("declared_zero_activity_abuse" in g for g in tws_section["known_gaps"])
    assert manifest.coverage.status is CoverageStatus.PARTIAL


def test_trade_commission_and_time_of_day_reach_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#535: ``ibCommission`` and the Flex time of day are admitted, not dropped."""

    import sys

    original = _xml

    def with_costs(*args: Any, **kwargs: Any) -> str:
        return original(*args, **kwargs).replace(
            'netCash="-10" ',
            'netCash="-10" ibCommission="-1.05" ibCommissionCurrency="EUR" '
            'dateTime="20260105;093015" ',
        )

    monkeypatch.setattr(sys.modules[__name__], "_xml", with_costs)
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    timed = [row for row in catalog["transactions"] if "commission" in row]
    assert timed
    for row in timed:
        assert row["commission"] == {
            "currency": "EUR",
            "status": "AVAILABLE",
            "value": "-1.05",
        }
        assert row["executed_time"] == "09:30:15"
        assert row["timing_granularity"] == "DATETIME"
    assert all(
        row["timing_granularity"] == "DATETIME"
        for row in catalog["flows"]
        if "event_time" in row
    )


def test_trade_order_reference_reaches_the_catalog_as_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#567: the provider tag a nested strategy resolves from is kept verbatim."""

    import sys

    original = _xml

    def with_reference(*args: Any, **kwargs: Any) -> str:
        return original(*args, **kwargs).replace(
            'netCash="-10" ',
            'netCash="-10" orderReference="1234567-BasedonSomeBookLive" ',
        )

    monkeypatch.setattr(sys.modules[__name__], "_xml", with_reference)
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    tagged = [row for row in catalog["transactions"] if "order_reference" in row]
    assert tagged
    assert {row["order_reference"] for row in tagged} == {"1234567-BasedonSomeBookLive"}


def test_trade_quantity_and_prices_reach_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#567: a trade's signed shares, execution price and close price are kept."""

    import sys

    original = _xml

    def with_prices(*args: Any, **kwargs: Any) -> str:
        return original(*args, **kwargs).replace(
            'netCash="-10" ',
            'netCash="-10" tradePrice="10.25" closePrice="10.5" ',
        )

    monkeypatch.setattr(sys.modules[__name__], "_xml", with_prices)
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    trades = [row for row in catalog["transactions"] if row["kind"].startswith("TRADE")]
    assert trades
    assert {row["quantity"] for row in trades} == {"1"}
    assert {row["execution_price"] for row in trades} == {"10.25"}
    assert {row["close_price"] for row in trades} == {"10.5"}


def _positions_by_day(catalog: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    by_day: dict[str, list[dict[str, Any]]] = {}
    for row in catalog["positions"]:
        by_day.setdefault(row["as_of_date"], []).append(row)
    return by_day


def test_position_symbol_is_the_one_its_own_statement_element_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2.1 Q2: one conid reported as WILC and then WILCF keeps both, by date.

    IBKR re-reports a conid under another symbol when the listing changes (BSL and
    BSLd, WILC NASDAQ and WILCF PINK, RLYB and RLYB.OLD).  The rule is that a
    position row carries the symbol and listing of the OpenPosition element it was
    read from, for that statement date, and that the symbol is never resolved per
    conid across dates.
    """

    import re
    import sys

    original = _xml

    def relisted(*args: Any, **kwargs: Any) -> str:
        text = original(*args, **kwargs)
        # args[1] is the statement day; from 2026-01-05 the conid trades as WILCF.
        late = args[1] >= date(2026, 1, 5)
        symbol, exchange = ("WILCF", "PINK") if late else ("WILC", "NASDAQ")
        return re.sub(
            r'symbol="SYNTH"',
            f'symbol="{symbol}" listingExchange="{exchange}"',
            text,
        )

    monkeypatch.setattr(sys.modules[__name__], "_xml", relisted)
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    by_day = _positions_by_day(catalog)
    assert len({row["security_id"] for rows in by_day.values() for row in rows}) == 1
    for day, rows in by_day.items():
        expected = ("WILCF", "PINK") if day >= "2026-01-05" else ("WILC", "NASDAQ")
        assert {(row["symbol"], row["listing_exchange"]) for row in rows} == {expected}
    # The security table never carries a per-conid symbol: it would be ambiguous.
    assert all("symbol" not in row for row in catalog["securities"])


def test_position_without_a_stated_symbol_carries_no_symbol_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    original = _xml

    def blank(*args: Any, **kwargs: Any) -> str:
        return original(*args, **kwargs).replace('symbol="SYNTH"', 'symbol=""')

    monkeypatch.setattr(sys.modules[__name__], "_xml", blank)
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    assert catalog["positions"]
    assert all(
        "symbol" not in row and "listing_exchange" not in row
        for row in catalog["positions"]
    )


def test_position_symbol_and_asset_category_reach_the_ledger_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger row keeps the catalog's identity facts (fact-admission gate)."""

    import sys

    import check_fact_admission as gate

    original = _xml

    def classified(*args: Any, **kwargs: Any) -> str:
        return original(*args, **kwargs).replace(
            'symbol="SYNTH"',
            'symbol="SYNTH" assetCategory="STK" subCategory="COMMON" '
            'listingExchange="NYSE"',
        )

    monkeypatch.setattr(sys.modules[__name__], "_xml", classified)
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    rows = catalog["positions"]
    assert {row["asset_category"] for row in rows} == {"STK"}
    projected, _ = ledger._project_account_facts(  # noqa: SLF001
        "ibkr",
        "generation-ibkr",
        {
            **{fact: [] for fact in ledger._ACCOUNT_FACTS["ibkr"]},  # noqa: SLF001
            "positions": rows,
        },
        {row["account_id"] for row in rows},
        {row["strategy_id"] for row in rows if row["strategy_id"]},
        {
            account: [{"effective_start": "2026-01-01", "strategy_id": "strategy-x"}]
            for account in {row["account_id"] for row in rows}
        },
    )
    assert projected["positions"]
    assert gate.dropped_facts(rows, projected["positions"]) == []
    assert {row["symbol"] for row in projected["positions"]} == {"SYNTH"}
    assert {row["asset_category"] for row in projected["positions"]} == {"STK"}


@pytest.mark.parametrize(
    "buy_sell, reported, signed",
    [
        ("SELL", "10", "-10"),
        ("SELL", "-10", "-10"),
        ("BUY", "10", "10"),
        ("BUY", "-10", "10"),
    ],
)
def test_trade_quantity_sign_follows_buy_sell_not_the_reported_sign(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    buy_sell: str,
    reported: str,
    signed: str,
) -> None:
    import re
    import sys

    original = _xml

    def with_side(*args: Any, **kwargs: Any) -> str:
        text = original(*args, **kwargs)
        text = re.sub(r'quantity="1" netCash', f'quantity="{reported}" netCash', text)
        return re.sub(r'buySell="[A-Z]+"', f'buySell="{buy_sell}"', text)

    monkeypatch.setattr(sys.modules[__name__], "_xml", with_side)
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    trades = [row for row in catalog["transactions"] if row["kind"].startswith("TRADE")]
    assert trades and {row["quantity"] for row in trades} == {signed}


def test_trade_without_prices_adds_no_price_keys(tmp_path: Path) -> None:
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    trades = [row for row in catalog["transactions"] if row["kind"].startswith("TRADE")]
    assert all("quantity" in row for row in trades)
    assert all(
        "execution_price" not in row and "close_price" not in row for row in trades
    )


def test_trade_without_an_order_reference_adds_no_key(tmp_path: Path) -> None:
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    assert all("order_reference" not in row for row in catalog["transactions"])


def test_trade_without_commission_or_time_stays_date_only(tmp_path: Path) -> None:
    catalog, _manifest, _payload = build_generation(_spec(tmp_path))

    trades = [
        row for row in catalog["transactions"] if str(row["kind"]).startswith("TRADE:")
    ]
    assert trades
    for row in trades:
        assert "commission" not in row and "executed_time" not in row
        assert row["timing_granularity"] == "DATE_ONLY"


def test_flex_time_of_day_is_kept_as_reported() -> None:
    from quant_engine.ibkr.flex import _time_of_day

    assert _time_of_day("20260105;093015") == "09:30:15"
    assert _time_of_day("2026-01-05, 09:30:15") == "09:30:15"
    assert _time_of_day("2026-01-05") is None
    assert _time_of_day("20260105") is None
    assert _time_of_day(None) is None
    with pytest.raises(FlexValidationError):
        _time_of_day("20260105;253015")


def _statement_for(tmp_path: Path, account: str, day: date) -> Any:
    path = tmp_path / f"{account}-{day.isoformat()}.xml"
    path.write_text(_xml(account, day, "100"), encoding="utf-8")
    return parse_flex_file(path, artifact_id=f"selected/{path.name}").statements[0]


def test_an_account_whose_history_stops_before_the_latest_day_is_refused(
    tmp_path: Path,
) -> None:
    days = [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)]
    statements = [_statement_for(tmp_path, "RAW-A", day) for day in days]
    statements += [_statement_for(tmp_path, "RAW-B", day) for day in days[:2]]
    crosswalk = {"RAW-A": "account-aaaa", "RAW-B": "account-bbbb"}
    with pytest.raises(
        IbkrGenerationError, match="does not reach the latest statement day"
    ):
        ibkr_generation._flex_history_coverage(statements, crosswalk)
    # the message names the account and the span, so the exact atom can be declared
    atom = "missing weekday statement for account-bbbb: 2026-01-06 to 2026-01-07"
    with pytest.raises(IbkrGenerationError, match=atom):
        ibkr_generation._flex_history_coverage(statements, crosswalk)
    coverage = ibkr_generation._flex_history_coverage(
        statements, crosswalk, frozenset({atom})
    )
    assert coverage["known_gaps"] == [atom] and coverage["status"] == "PARTIAL"


def test_every_account_reaching_the_latest_weekday_is_complete(tmp_path: Path) -> None:
    friday, monday = date(2026, 1, 9), date(2026, 1, 12)
    statements = [
        _statement_for(tmp_path, account, day)
        for account in ("RAW-A", "RAW-B")
        for day in (friday, monday)
    ]
    coverage = ibkr_generation._flex_history_coverage(
        statements, {"RAW-A": "account-aaaa", "RAW-B": "account-bbbb"}
    )
    assert coverage["known_gaps"] == []
    assert coverage["status"] == "COMPLETE_WITHIN_DECLARED_BOUNDARY"


# --- Flex-only (spec schema 4): the TWS snapshot is expunged ------------------------


def _flex_only_variant(spec_path: Path, tmp_path: Path, name: str) -> Path:
    """The same Flex inputs with the TWS source dropped, as spec schema 4."""
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["sources"] = [
        item for item in spec["sources"] if item["role"] != "TWS_CURRENT_SNAPSHOT"
    ]
    spec["schema_version"] = 4
    spec.setdefault("declared_zero_activity_accounts", [])
    out = tmp_path / name
    out.write_bytes(canonical_json_bytes(spec))
    return out


_TWS_CHECK_AND_COVERAGE = {"tws-current-overlap", "TWS_CURRENT_STATE"}
_TWS_CATALOG_KEYS = {"tws_account_values", "tws_current_positions", "tws_current_state"}


def _non_tws(catalog: dict[str, Any]) -> dict[str, Any]:
    """Everything in a with-TWS catalog that is not a TWS record, check or coverage."""
    out = {k: v for k, v in catalog.items() if k not in _TWS_CATALOG_KEYS}
    out["fact_coverage"] = [
        item
        for item in catalog["fact_coverage"]
        if item["fact_type"] not in _TWS_CHECK_AND_COVERAGE
    ]
    out["reconciliation_checks"] = [
        item
        for item in catalog["reconciliation_checks"]
        if item["check_id"] not in _TWS_CHECK_AND_COVERAGE
    ]
    return out


@pytest.mark.parametrize("variant", ["refreshed", "declared"])
def test_flex_only_build_leaves_every_published_fact_byte_identical(
    tmp_path: Path, variant: str
) -> None:
    with_tws_spec = (
        _refreshed_spec(tmp_path)
        if variant == "refreshed"
        else _declared_account_spec(tmp_path)
    )
    flex_only_spec = _flex_only_variant(with_tws_spec, tmp_path, "flex-only.json")
    with_tws, with_manifest, _ = build_generation(with_tws_spec)
    flex_only, flex_manifest, flex_bytes = build_generation(flex_only_spec)

    # Every fact the provider ledger ingests, plus every other non-TWS catalog section.
    ingested = ledger._ACCOUNT_FACTS["ibkr"]
    assert {"nav_observations", "positions", "transactions"} <= set(ingested)
    for fact in (*ingested, "accounts", "securities", "fx_observations"):
        if fact in with_tws or fact in flex_only:
            assert canonical_json_bytes(flex_only[fact]) == canonical_json_bytes(
                with_tws[fact]
            ), fact
    expected = _non_tws(with_tws)
    # The only non-TWS field a TWS snapshot can move is the newer observation date.
    expected["as_of_date"] = flex_only["as_of_date"]
    expected["catalog_schema_version"] = 9
    assert canonical_json_bytes(flex_only) == canonical_json_bytes(expected)

    # Nothing TWS-shaped is left anywhere in the catalog or the manifest.
    assert not _TWS_CATALOG_KEYS & set(flex_only)
    assert b"tws" not in flex_bytes.lower()
    assert "tws_current_state" not in flex_manifest.coverage.fact_types
    assert "tws_current_state" in with_manifest.coverage.fact_types
    assert flex_manifest.coverage.status is with_manifest.coverage.status or (
        # the with-TWS build is PARTIAL only for TWS-origin gap text
        with_manifest.coverage.status is CoverageStatus.PARTIAL
        and all(
            "tws" in gap.lower()
            or gap.startswith("account_topology:snapshot_only:")
            or gap.startswith("Zero API order rows")
            for gap in with_manifest.coverage.known_gaps
        )
    )
    assert not any("tws" in gap.lower() for gap in flex_manifest.coverage.known_gaps)


def test_flex_only_status_ignores_tws_gap_text_but_keeps_flex_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    topology = _topology_diff_spec(tmp_path)
    _, tws_manifest, _ = build_generation(topology)
    assert tws_manifest.coverage.status is CoverageStatus.PARTIAL
    flex_only_spec = _flex_only_variant(topology, tmp_path, "flex-only-topology.json")
    _, flex_manifest, _ = build_generation(flex_only_spec)
    assert (
        flex_manifest.coverage.status
        is CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
    )
    assert flex_manifest.coverage.known_gaps == ()

    # A Flex gap still decides PARTIAL, in the same shape as before.
    real = ibkr_generation._flex_history_coverage
    atom = "missing weekday statement for account-zzzz: 2026-01-06 to 2026-01-07"

    def with_flex_gap(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {**real(*args, **kwargs), "known_gaps": [atom], "status": "PARTIAL"}

    monkeypatch.setattr(ibkr_generation, "_flex_history_coverage", with_flex_gap)
    catalog, partial, _ = build_generation(flex_only_spec)
    assert partial.coverage.status is CoverageStatus.PARTIAL
    assert partial.coverage.known_gaps == (atom,)
    assert "tws_current_state" not in catalog


def test_flex_only_spec_refuses_a_tws_snapshot_and_requires_a_refresh(
    tmp_path: Path,
) -> None:
    spec_path = _refreshed_spec(tmp_path)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    spec["schema_version"] = 4
    spec["declared_zero_activity_accounts"] = []
    with_snapshot = tmp_path / "flex-only-with-snapshot.json"
    with_snapshot.write_bytes(canonical_json_bytes(spec))
    with pytest.raises(IbkrGenerationError, match="no TWS snapshot"):
        build_generation(with_snapshot)
    spec["sources"] = [
        item for item in spec["sources"] if item["role"] == "PRIMARY_FLEX_ACTIVITY"
    ]
    no_refresh = tmp_path / "flex-only-no-refresh.json"
    no_refresh.write_bytes(canonical_json_bytes(spec))
    with pytest.raises(IbkrGenerationError):
        build_generation(no_refresh)


def test_flex_only_stage_summary_has_no_tws_echo(tmp_path: Path) -> None:
    spec = _flex_only_variant(_declared_account_spec(tmp_path), tmp_path, "fo.json")
    summary = stage_generation_candidate(spec, tmp_path / "out")
    assert summary["coverage_status"] == "COMPLETE_WITHIN_DECLARED_BOUNDARY"
    assert not [key for key in summary if key.startswith("tws")]


def test_a_base_only_cash_line_becomes_a_net_loan_row_not_a_dropped_loan(
    tmp_path: Path,
) -> None:
    """Kill test (#894): Flex states a margin loan only on the BASE_SUMMARY line."""

    path = tmp_path / "base-only.xml"
    path.write_text(
        _xml(
            "SYNTH-RAW",
            date(2026, 1, 3),
            "114",
            native_sections=(
                '<CashReport><CashReportCurrency accountId="SYNTH-RAW" '
                'currency="BASE_SUMMARY" levelOfDetail="BaseCurrency" '
                'fromDate="20260103" toDate="20260103" startingCash="-50" '
                'endingCash="-50" endingSettledCash="-50" brokerInterest="-1" />'
                '<CashReportCurrency accountId="SYNTH-RAW" currency="EUR" '
                'levelOfDetail="Currency" fromDate="20260103" toDate="20260103" '
                'startingCash="5" endingCash="5" endingSettledCash="5" />'
                "</CashReport>"
            ),
        ),
        encoding="utf-8",
    )
    statement = parse_flex_file(path, artifact_id="synthetic/base-only.xml").statements[
        0
    ]
    catalog = ibkr_generation._normalize(
        [statement],
        {
            "accounts": [
                {
                    "account_id": "account-ibkr-synthetic",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                }
            ],
            "assignments": [],
        },
        {"SYNTH-RAW": "account-ibkr-synthetic"},
        [],
        frozenset(),
        0,
        None,
    )
    rows = catalog["financing_liability_observations"]
    base = [r for r in rows if r["aggregation_level"] == "BASE_SUMMARY"]
    assert {r["classification"] for r in base} == {"NET_CASH_DEBIT_BALANCE"}
    assert {r["amount"]["value"] for r in base} == {"-50"}
    assert {r["amount"]["currency"] for r in base} == {"USD"}
    currency = [r for r in rows if r["aggregation_level"] == "CURRENCY"]
    assert {r["classification"] for r in currency} == {"CASH_BALANCE"}
    # the two levels never share a record id, so a consumer can sum one level
    assert len({r["record_id"] for r in rows}) == len(rows)


FULL_ZERO_NAV = (
    'stock="0" options="0" bonds="0" commodities="0" funds="0" notes="0" crypto="0" '
    'cfdUnrealizedPl="0" forexCfdUnrealizedPl="0" interestAccruals="0" '
    'brokerInterestAccrualsComponent="0" marginFinancingChargeAccruals="0"'
)


def _full_nav(xml: str) -> str:
    return xml.replace('total="114"', 'total="114" ' + FULL_ZERO_NAV, 1)


def _coverage_catalog(tmp_path: Path, xml: str) -> dict[str, Any]:
    path = tmp_path / "coverage.xml"
    path.write_text(xml, encoding="utf-8")
    statement = parse_flex_file(path, artifact_id="synthetic/coverage.xml").statements[
        0
    ]
    return ibkr_generation._normalize(
        [statement],
        {
            "accounts": [
                {
                    "account_id": "account-ibkr-synthetic",
                    "base_currency": "USD",
                    "role": "INVESTMENT",
                }
            ],
            "assignments": [],
        },
        {"SYNTH-RAW": "account-ibkr-synthetic"},
        [],
        frozenset(),
        0,
        None,
    )


def _exposure(catalog: dict[str, Any]) -> dict[str, Any]:
    return next(
        row
        for row in catalog["leverage_exposure_observations"]
        if row["measurement_basis"] == "GROSS_POSITION_MARKET_VALUE"
    )


def test_an_empty_open_positions_section_is_zero_exposure_bound_to_the_statement(
    tmp_path: Path,
) -> None:
    """Kill test (control 2026-11-13): zero positions are zero exposure when the
    statement carries the section; a missing section is not captured; a position
    reported under another account makes the figure ambiguous."""

    day = date(2026, 1, 3)
    full = _full_nav(_xml("SYNTH-RAW", day, "114"))
    rows = full.split("<OpenPosition ")
    assert len(rows) == 2
    empty_section = (
        rows[0] + "</OpenPositions>" + rows[1].split("</OpenPositions>", 1)[1]
    )
    zero = _exposure(_coverage_catalog(tmp_path, empty_section))
    assert zero["amount"] == {"currency": "USD", "status": "AVAILABLE", "value": "0"}
    assert zero["source_account_scope"] == "STATEMENT_ACCOUNT"

    with pytest.raises(Exception, match="OpenPositions"):  # a missing section refuses
        _coverage_catalog(
            tmp_path, _xml("SYNTH-RAW", day, "114", omit_section="OpenPositions")
        )

    other = full.replace(
        '<OpenPosition accountId="SYNTH-RAW"', '<OpenPosition accountId="OTHER-RAW"'
    )
    ambiguous = _exposure(_coverage_catalog(tmp_path, other))
    assert ambiguous["amount"]["status"] != "AVAILABLE"
    assert ambiguous["source_account_scope"] == "AMBIGUOUS_REPORTED_ACCOUNT"

    assert _exposure(_coverage_catalog(tmp_path, full))["amount"]["value"] == "20"


def test_an_empty_interest_accruals_section_is_recorded_distinct_from_a_missing_one(
    tmp_path: Path,
) -> None:
    day = date(2026, 1, 3)

    def empty_rows(xml: str) -> list[dict[str, Any]]:
        return [
            row
            for row in _coverage_catalog(tmp_path, xml)["financing_cost_observations"]
            if row["measurement_basis"] == "ACCRUAL_SECTION_EMPTY"
        ]

    absent = _xml("SYNTH-RAW", day, "114")
    assert empty_rows(absent) == []
    present = _xml("SYNTH-RAW", day, "114", native_sections="<InterestAccruals/>")
    rows = empty_rows(present)
    assert len(rows) == 1
    assert rows[0]["period_end"] == "2026-01-03"
    assert rows[0]["classification"] == "NO_ACCRUALS_REPORTED"
    withrows = _xml(
        "SYNTH-RAW",
        day,
        "114",
        native_sections=(
            '<InterestAccruals><InterestAccrualsCurrency accountId="SYNTH-RAW" '
            'currency="USD" fromDate="20260102" toDate="20260103" '
            'startingAccrualBalance="0" interestAccrued="-1" accrualReversal="1" '
            'endingAccrualBalance="0" fxTranslation="0" /></InterestAccruals>'
        ),
    )
    assert empty_rows(withrows) == []


def _empty_positions(xml: str) -> str:
    head, rest = xml.split("<OpenPosition ", 1)
    return head + "</OpenPositions>" + rest.split("</OpenPositions>", 1)[1]


def _exposure_status(tmp_path: Path, xml: str) -> str:
    return str(_exposure(_coverage_catalog(tmp_path, xml))["amount"]["status"])


def test_zero_exposure_refuses_when_the_statement_says_otherwise(
    tmp_path: Path,
) -> None:
    """Kill tests (round-5 item 1): LOT-only or level-less rows, a SUMMARY row without
    accountId, and NAV holdings with no positions all leave exposure UNAVAILABLE."""

    day = date(2026, 1, 3)
    full = _full_nav(_xml("SYNTH-RAW", day, "114"))
    clean_empty = _empty_positions(full)
    assert _exposure_status(tmp_path, clean_empty) == "AVAILABLE"

    lot_only = full.replace(
        'levelOfDetail="SUMMARY" conid="100"', 'levelOfDetail="LOT" conid="100"'
    )
    assert lot_only != full
    assert _exposure_status(tmp_path, lot_only) != "AVAILABLE"
    no_level = full.replace('levelOfDetail="SUMMARY" conid="100"', 'conid="100"')
    assert _exposure_status(tmp_path, no_level) != "AVAILABLE"

    no_account = full.replace('<OpenPosition accountId="SYNTH-RAW"', "<OpenPosition")
    assert no_account != full
    assert _exposure_status(tmp_path, no_account) != "AVAILABLE"

    for attribute in (
        'stock="100"',
        'crypto="50"',
        'forexCfdUnrealizedPl="7"',
        'stockLong="100"',
        'slbDirectSecuritiesLent="9"',
    ):
        name = attribute.split("=")[0]
        holdings = (
            clean_empty.replace(f'{name}="0"', attribute)
            if f'{name}="0"' in clean_empty
            else clean_empty.replace('total="114"', 'total="114" ' + attribute)
        )
        assert holdings != clean_empty
        assert _exposure_status(tmp_path, holdings) != "AVAILABLE", attribute
    # silence is not zero: a core holdings attribute missing, or none stated at all
    silent = clean_empty.replace(' crypto="0"', "")
    assert silent != clean_empty
    assert _exposure_status(tmp_path, silent) != "AVAILABLE"
    unstated = _empty_positions(_xml("SYNTH-RAW", day, "114"))
    assert _exposure_status(tmp_path, unstated) != "AVAILABLE"
    # an unverifiable figure is not an account ambiguity
    exposure = _exposure(_coverage_catalog(tmp_path, unstated))
    assert exposure["source_account_scope"] == "STATEMENT_ACCOUNT"
    assert exposure["unavailable_reason"] == "OPEN_POSITIONS_UNVERIFIED"


def test_an_empty_accrual_section_contradicted_by_the_statement_is_not_recorded(
    tmp_path: Path,
) -> None:
    """Kill tests (round-5 item 2): a nonzero NAV accrual, or a renamed child inside the
    section, never reads as 'no accruals'."""

    day = date(2026, 1, 3)

    def empty_rows(xml: str) -> list[dict[str, Any]]:
        return [
            row
            for row in _coverage_catalog(tmp_path, xml)["financing_cost_observations"]
            if row["measurement_basis"] == "ACCRUAL_SECTION_EMPTY"
        ]

    silent_base = _xml("SYNTH-RAW", day, "114", native_sections="<InterestAccruals/>")
    assert len(empty_rows(silent_base)) == 1
    assert empty_rows(silent_base)[0]["nav_interest_accruals_stated"] is False
    base = _full_nav(silent_base)
    assert empty_rows(base)[0]["nav_interest_accruals_stated"] is True
    for name, value in (
        ("interestAccruals", "-12.34"),
        ("brokerInterestAccrualsComponent", "-5"),
        ("marginFinancingChargeAccruals", "-1"),
    ):
        contradicted = base.replace(f'{name}="0"', f'{name}="{value}"')
        assert contradicted != base
        assert empty_rows(contradicted) == [], name
    # another interest component not on the core list is held to the same standard
    other = silent_base.replace(
        'total="114"', 'total="114" bondInterestAccrualsComponent="-3"'
    )
    assert empty_rows(other) == []
    renamed = _xml(
        "SYNTH-RAW",
        day,
        "114",
        native_sections="<InterestAccruals><InterestAccrualsByCurrency/></InterestAccruals>",
    )
    with pytest.raises(Exception, match="InterestAccruals"):
        _coverage_catalog(tmp_path, renamed)


def test_a_refresh_differing_only_in_section_presence_is_not_equal(
    tmp_path: Path,
) -> None:
    day = date(2026, 1, 3)
    path = tmp_path / "eq.xml"

    def parse(xml: str) -> Any:
        path.write_text(xml, encoding="utf-8")
        return parse_flex_file(path, artifact_id="synthetic/eq.xml").statements[0]

    absent = parse(_xml("SYNTH-RAW", day, "114"))
    present = parse(
        _xml("SYNTH-RAW", day, "114", native_sections="<InterestAccruals/>")
    )
    assert not ibkr_generation._statements_equal(absent, present)
    assert ibkr_generation._statements_equal(absent, absent)


def test_open_positions_variants_never_read_as_zero_exposure(tmp_path: Path) -> None:
    """Kill tests (round-5 a): LOT rows carrying another account, a renamed row tag, an
    unknown level, and any child at all keep exposure UNAVAILABLE; SUMMARY plus LOT rows
    of the statement's own account (the real shape) stay AVAILABLE."""

    day = date(2026, 1, 3)
    full = _full_nav(_xml("SYNTH-RAW", day, "114"))
    summary_row = full.split("<OpenPositions>", 1)[1].split("</OpenPositions>", 1)[0]
    lot_row = summary_row.replace('levelOfDetail="SUMMARY"', 'levelOfDetail="LOT"')
    assert lot_row != summary_row

    def with_children(children: str) -> str:
        head, rest = full.split("<OpenPositions>", 1)
        return (
            head
            + "<OpenPositions>"
            + children
            + "</OpenPositions>"
            + rest.split("</OpenPositions>", 1)[1]
        )

    assert (
        _exposure_status(tmp_path, with_children(summary_row + lot_row)) == "AVAILABLE"
    )
    other_lot = lot_row.replace('accountId="SYNTH-RAW"', 'accountId="OTHER-RAW"')
    assert _exposure_status(tmp_path, with_children(other_lot)) != "AVAILABLE"
    assert (
        _exposure_status(tmp_path, with_children(summary_row + other_lot))
        != "AVAILABLE"
    )
    renamed = summary_row.replace("OpenPosition ", "OpenPositionX ")
    for children in (renamed, summary_row + renamed):
        with pytest.raises(Exception, match="OpenPositions"):  # unparsed row: refused
            _exposure_status(tmp_path, with_children(children))
    odd_level = summary_row.replace('levelOfDetail="SUMMARY"', 'levelOfDetail="OTHER"')
    assert _exposure_status(tmp_path, with_children(odd_level)) != "AVAILABLE"
    assert _exposure_status(tmp_path, with_children("")) == "AVAILABLE"


def test_accrual_section_variants_never_read_as_an_empty_section(
    tmp_path: Path,
) -> None:
    """Kill tests (round-5 b): a renamed row, stray text, or a nested copy of the tag is
    refused; only a direct, childless, textless section is the broker's 'no accruals'."""

    day = date(2026, 1, 3)
    for sections in (
        "<InterestAccruals><InterestAccrual /></InterestAccruals>",
        "<InterestAccruals>unavailable</InterestAccruals>",
        "<Wrapper><InterestAccruals/></Wrapper>",
    ):
        with pytest.raises(Exception, match="InterestAccruals"):
            _coverage_catalog(
                tmp_path, _xml("SYNTH-RAW", day, "114", native_sections=sections)
            )
    ok = _coverage_catalog(
        tmp_path, _xml("SYNTH-RAW", day, "114", native_sections="<InterestAccruals/>")
    )
    assert any(
        r["measurement_basis"] == "ACCRUAL_SECTION_EMPTY"
        for r in ok["financing_cost_observations"]
    )


def test_unparsed_open_positions_content_refuses_the_parse(tmp_path: Path) -> None:
    """Kill test (round-7 F1): a renamed row or an error text inside OpenPositions is not
    an empty section; and gross long/short holdings do not net to zero."""

    day = date(2026, 1, 3)
    clean = _empty_positions(_full_nav(_xml("SYNTH-RAW", day, "114")))
    assert _exposure_status(tmp_path, clean) == "AVAILABLE"
    renamed = clean.replace(
        "<OpenPositions></OpenPositions>",
        '<OpenPositions><OpenPositionV2 positionValue="5000"/></OpenPositions>',
    )
    texted = clean.replace(
        "<OpenPositions></OpenPositions>",
        "<OpenPositions>error: data not ready</OpenPositions>",
    )
    for broken in (renamed, texted):
        assert broken != clean
        with pytest.raises(Exception, match="OpenPositions"):
            _coverage_catalog(tmp_path, broken)
    gross = clean.replace(
        'total="114"', 'total="114" stockLong="5000" stockShort="-5000"'
    )
    assert gross != clean
    assert _exposure_status(tmp_path, gross) != "AVAILABLE"


def test_section_attributes_and_rows_outside_the_section_are_never_benign(
    tmp_path: Path,
) -> None:
    """Kill tests (round-8): the sections carry no attributes (every pinned statement
    agrees), so an error="..." attribute refuses; OpenPosition rows outside the section
    are suspect, never collected; totalLong/totalShort are not holdings."""

    day = date(2026, 1, 3)
    clean = _empty_positions(_full_nav(_xml("SYNTH-RAW", day, "114")))
    assert _exposure_status(tmp_path, clean) == "AVAILABLE"

    attr = clean.replace("<OpenPositions>", '<OpenPositions error="data not ready">')
    assert attr != clean
    with pytest.raises(Exception, match="OpenPositions"):
        _coverage_catalog(tmp_path, attr)
    ia = _full_nav(
        _xml(
            "SYNTH-RAW",
            day,
            "114",
            native_sections='<InterestAccruals error="x"/>',
        )
    )
    with pytest.raises(Exception, match="InterestAccruals"):
        _coverage_catalog(tmp_path, ia)

    own = (
        '<OpenPosition accountId="SYNTH-RAW" reportDate="20260103" '
        'levelOfDetail="LOT" conid="100" currency="USD" position="2" '
        'positionValue="20" fxRateToBase="1" symbol="SYNTH" />'
    )
    no_account = own.replace('accountId="SYNTH-RAW" ', "").replace("LOT", "SUMMARY")
    other = own.replace("SYNTH-RAW", "OTHER-RAW").replace("LOT", "SUMMARY")
    for stray in (own, no_account, other):
        outside = clean.replace("</FlexStatement>", stray + "</FlexStatement>")
        assert outside != clean
        assert _exposure_status(tmp_path, outside) != "AVAILABLE", stray

    totals = clean.replace('total="114"', 'total="114" totalLong="5" totalShort="-5"')
    assert _exposure_status(tmp_path, totals) == "AVAILABLE"


def test_a_blank_or_non_numeric_nav_attribute_is_unknown_never_zero(
    tmp_path: Path,
) -> None:
    """Kill tests (final round P1-B): a blank, whitespace or non-numeric holding or
    interest attribute makes the evidence unverifiable (no zero exposure, no empty row)."""

    day = date(2026, 1, 3)
    clean = _empty_positions(_full_nav(_xml("SYNTH-RAW", day, "114")))
    assert _exposure_status(tmp_path, clean) == "AVAILABLE"
    for blank in ('stockLong=""', 'stockLong="  "', 'crypto=""'):
        name = blank.split("=")[0]
        broken = (
            clean.replace(f'{name}="0"', blank)
            if f'{name}="0"' in clean
            else clean.replace('total="114"', 'total="114" ' + blank)
        )
        assert broken != clean
        assert _exposure_status(tmp_path, broken) != "AVAILABLE", blank

    base = _full_nav(
        _xml("SYNTH-RAW", day, "114", native_sections="<InterestAccruals/>")
    )

    def empty_rows(xml: str) -> list[dict[str, Any]]:
        return [
            r
            for r in _coverage_catalog(tmp_path, xml)["financing_cost_observations"]
            if r["measurement_basis"] == "ACCRUAL_SECTION_EMPTY"
        ]

    assert len(empty_rows(base)) == 1
    for blank in (
        'bondInterestAccrualsComponent=""',
        'bondInterestAccrualsComponent=" "',
    ):
        broken = base.replace('total="114"', 'total="114" ' + blank)
        assert empty_rows(broken) == [], blank


def test_published_record_ids_cover_the_final_row(tmp_path: Path) -> None:
    """Kill test (final round): the exposure and empty-accrual record ids are hashes of the
    row as published (scope, reason, date included), so changing any of those changes
    the id."""

    day = date(2026, 1, 3)
    clean = _full_nav(
        _xml("SYNTH-RAW", day, "114", native_sections="<InterestAccruals/>")
    )
    unverified = _empty_positions(_xml("SYNTH-RAW", day, "114"))  # NAV holdings silent
    verified = _empty_positions(clean)
    for xml, prefix in (
        (unverified, "leverage-exposure"),
        (verified, "leverage-exposure"),
    ):
        row = _exposure(_coverage_catalog(tmp_path, xml))
        final = {k: v for k, v in row.items() if k != "record_id"}
        assert row["record_id"] == ibkr_generation._record_id(prefix, final)
        for key, other in (
            ("source_account_scope", "SOMETHING_ELSE"),
            ("as_of_date", "2000-01-01"),
        ):
            assert (
                ibkr_generation._record_id(prefix, {**final, key: other})
                != row["record_id"]
            )
    assert _exposure(_coverage_catalog(tmp_path, unverified))["unavailable_reason"]
    empty = next(
        r
        for r in _coverage_catalog(tmp_path, verified)["financing_cost_observations"]
        if r["measurement_basis"] == "ACCRUAL_SECTION_EMPTY"
    )
    final_empty = {k: v for k, v in empty.items() if k != "record_id"}
    assert empty["record_id"] == ibkr_generation._record_id(
        "financing-cost", final_empty
    )
    assert (
        ibkr_generation._record_id(
            "financing-cost", {**final_empty, "nav_interest_accruals_stated": False}
        )
        != empty["record_id"]
    )


def test_a_non_blank_non_numeric_nav_attribute_refuses_the_statement(
    tmp_path: Path,
) -> None:
    """Kill test (final round F1): only blank/whitespace is 'unknown'; any other
    non-numeric or non-finite holding/interest attribute refuses the whole file, with
    positions present too (as it always did)."""

    day = date(2026, 1, 3)
    with_positions = _full_nav(_xml("SYNTH-RAW", day, "114"))
    assert _exposure_status(tmp_path, with_positions) == "AVAILABLE"
    for attribute in (
        'stock="NaN"',
        'stockLong="n/a"',
        'bondInterestAccrualsComponent="Infinity"',
        'crypto="x"',
    ):
        name = attribute.split("=")[0]
        broken = (
            with_positions.replace(f'{name}="0"', attribute)
            if f'{name}="0"' in with_positions
            else with_positions.replace('total="114"', 'total="114" ' + attribute)
        )
        assert broken != with_positions
        with pytest.raises(Exception, match="nav\."):
            _coverage_catalog(tmp_path, broken)


def test_lot_rows_must_be_covered_by_their_own_summary_instrument(
    tmp_path: Path,
) -> None:
    """Kill tests (final round, Astra/Opus): exposure reads SUMMARY rows, so every LOT
    instrument needs a SUMMARY row of the same instrument whose quantity and value the
    LOT rows add up to; otherwise the figure is unverified (OPEN_POSITIONS_UNVERIFIED)."""

    day = date(2026, 1, 3)
    full = _full_nav(_xml("SYNTH-RAW", day, "114"))
    head, rest = full.split("<OpenPositions>", 1)
    tail = rest.split("</OpenPositions>", 1)[1]

    def row(level: str, conid: str, position: str, value: str) -> str:
        return (
            f'<OpenPosition accountId="SYNTH-RAW" reportDate="20260103" '
            f'levelOfDetail="{level}" conid="{conid}" currency="USD" position="{position}" '
            f'positionValue="{value}" fxRateToBase="1" symbol="S{conid}" />'
        )

    def with_rows(*rows: str) -> str:
        return head + "<OpenPositions>" + "".join(rows) + "</OpenPositions>" + tail

    covered = with_rows(row("SUMMARY", "100", "2", "20"), row("LOT", "100", "2", "20"))
    assert _exposure_status(tmp_path, covered) == "AVAILABLE"
    two_lots = with_rows(
        row("SUMMARY", "100", "3", "30"),
        row("LOT", "100", "1", "10"),
        row("LOT", "100", "2", "20"),
    )
    assert _exposure_status(tmp_path, two_lots) == "AVAILABLE"
    astra = with_rows(row("SUMMARY", "100", "0", "0"), row("LOT", "200", "5", "5000"))
    opus = with_rows(row("SUMMARY", "100", "2", "20"), row("LOT", "200", "2", "20"))
    short_quantity = with_rows(
        row("SUMMARY", "100", "3", "20"), row("LOT", "100", "2", "20")
    )
    short_value = with_rows(
        row("SUMMARY", "100", "2", "5000"), row("LOT", "100", "2", "20")
    )
    for broken in (astra, opus, short_quantity, short_value):
        assert _exposure_status(tmp_path, broken) != "AVAILABLE"
        exposure = _exposure(_coverage_catalog(tmp_path, broken))
        assert exposure["unavailable_reason"] == "OPEN_POSITIONS_UNVERIFIED"


def test_a_declared_non_trading_day_does_not_split_the_history(tmp_path: Path) -> None:
    days = [date(2026, 1, 5), date(2026, 1, 7)]
    statements = [_statement_for(tmp_path, "RAW-A", day) for day in days]
    crosswalk = {"RAW-A": "account-aaaa"}
    split = ibkr_generation._flex_history_coverage(statements, crosswalk)
    assert len(split["accounts"][0]["intervals"]) == 2

    coverage = ibkr_generation._flex_history_coverage(
        statements, crosswalk, non_trading_days=frozenset({date(2026, 1, 6)})
    )

    assert coverage["known_gaps"] == []
    assert len(coverage["accounts"][0]["intervals"]) == 1
    assert coverage["accounts"][0]["statement_count"] == 2


def test_a_declared_non_trading_day_with_a_statement_is_refused(tmp_path: Path) -> None:
    day = date(2026, 1, 6)
    statements = [_statement_for(tmp_path, "RAW-A", day)]
    with pytest.raises(IbkrGenerationError, match="declared non-trading day"):
        ibkr_generation._flex_history_coverage(
            statements, {"RAW-A": "account-aaaa"}, non_trading_days=frozenset({day})
        )


def test_lot_quantities_may_differ_from_the_summary_only_by_print_rounding() -> None:
    """Fractional lots after a reverse split sum to 28.444400002 against 28.4444."""

    def section(second: str) -> list[ET.Element]:
        rows = (
            ("SUMMARY", "28.4444", "58.03"),
            ("LOT", "18.222193750", "37.18"),
            ("LOT", second, "20.85"),
        )
        return [
            ET.fromstring(
                "<OpenPositions>"
                + "".join(
                    f'<OpenPosition levelOfDetail="{level}" conid="1" position="{position}" positionValue="{value}"/>'
                    for level, position, value in rows
                )
                + "</OpenPositions>"
            )
        ]

    assert _lot_coverage_gaps(section("10.222206252")) == 0
    assert _lot_coverage_gaps(section("10.222106250")) == 1
