"""Build one deterministic provider-to-ledger admission candidate.

The tool performs no network or credential operation. It reads only exact local
provider generations and hash-bound portfolio evidence named by a private spec.
Provider observations are retained separately from authority; only account-live
facts with an accepted account and effective strategy assignment can affect the
canonical portfolio projection.
"""

from __future__ import annotations

import argparse
import base64
from collections import defaultdict
import csv
import dataclasses
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, localcontext
from functools import wraps
import hashlib
import importlib.util
import io
import itertools
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
from typing import Any, Callable, Final, Mapping, NamedTuple, Sequence
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import account_financing
import event_completeness
import quantbase_fund_days
import schwab_leverage_observations
import schwab_margin_interest
import zero_financing_replay
import zero_financing_statements

import quant_engine.schwab as schwab
from quant_engine.core import check_entry_interpreter
from quant_engine.core import (
    AdapterIdentity,
    CoverageClaim,
    CoverageStatus,
    GenerationManifest,
    ProviderDescriptor,
    ProviderRegistry,
    SourceArtifact,
    VerificationStatus,
    hash_file,
    rename_directory_with_retry,
)
from quant_engine.core.contracts import canonical_json_bytes
from quant_engine.portfolio_ledger import shared_provider_live_blocks
from quant_engine.core.publication import CurrentPointer
from quant_engine.portfolio_ledger import (
    AdmissionDisposition,
    DatasetDispositionAction,
    DatasetItemKind,
    EvidenceLayer,
    GenerationQualification,
    ProviderDatasetDisposition,
    ProviderDatasetInventoryItem,
    ProviderFactAdmission,
    ProviderGenerationIdentity,
    admitted_binding_set_digest,
    product_data_class_set_digest,
    provider_upstream_inventory_digest,
    validate_admit_or_declare_receipt,
    validate_dataset_dispositions,
    validate_provider_authority,
)
from quant_engine.portfolio_ledger import run_observation_identity
from quant_engine.portfolio_ledger.returns import (
    AVAILABLE,
    DATE_ONLY,
    EXACT_TIMESTAMP,
    NEGATIVE_CAPITAL_BASE,
    NO_SUBPERIOD_AFTER_OPENING,
    OPENING_FIRST_POSITIVE_ON_OR_AFTER_START,
    ZERO_CAPITAL_RETURN_UNDEFINED,
    FlowLeg,
    OpeningPoint,
    ReturnsError,
    SubperiodLink,
    link_epoch,
    opening_point,
)


SCHEMA_VERSION: Final = 2
CATALOG_SCHEMA_VERSION: Final = 2
ADMIT_OR_DECLARE_SCHEMA_VERSION: Final = 1
ADAPTER_VERSION: Final = "5"
REPOSITORY_ROOT: Final = Path(__file__).resolve().parents[1]
_PROVIDER_REGISTRY: Final = ProviderRegistry()
for _descriptor in (
    ProviderDescriptor(
        provider_id="alpaca",
        catalog_filename="alpaca-generation.json",
        catalog_schema_versions=frozenset({1}),
        account_facts=("nav_observations", "positions", "transactions"),
        source_segment="alpaca-account-generation",
    ),
    ProviderDescriptor(
        provider_id="fidelity",
        catalog_filename="fidelity-generation.json",
        catalog_schema_versions=frozenset({1}),
        account_facts=("cash_flows", "corporate_actions", "transactions"),
        source_segment="fidelity-account-generation",
    ),
    ProviderDescriptor(
        provider_id="ibkr",
        catalog_filename="ibkr-catalog.json",
        catalog_schema_versions=frozenset({3, 4, 5, 6, 7, 8, 9}),
        account_facts=(
            "capital_anchors",
            "corporate_actions",
            "financing_cost_observations",
            "financing_liability_observations",
            "flows",
            "leverage_exposure_observations",
            "nav_observations",
            "positions",
            "transactions",
        ),
        source_segment="ibkr-account-generation",
    ),
    ProviderDescriptor(
        provider_id="matrixport",
        catalog_filename="catalog.json",
        catalog_schema_versions=frozenset({1, 2}),
        account_facts=("capital_anchors", "nav_observations", "positions"),
        source_segment="matrixport-account-generation",
    ),
    ProviderDescriptor(
        provider_id="portfolio123",
        catalog_filename="portfolio123-generation.json",
        catalog_schema_versions=frozenset({1}),
        account_facts=(),
        source_segment="portfolio123-model-generation",
    ),
    ProviderDescriptor(
        provider_id="quantbase",
        catalog_filename="quantbase-generation.json",
        catalog_schema_versions=frozenset({1}),
        account_facts=(
            "capital_anchors",
            "flows",
            "nav_observations",
            "positions",
            "transactions",
        ),
        source_segment="quantbase-account-generation",
    ),
    ProviderDescriptor(
        provider_id="schwab",
        catalog_filename="schwab-generation.json",
        catalog_schema_versions=frozenset({1, 2, 3}),
        account_facts=("nav_observations", "positions", "transactions"),
        source_segment="schwab-account-generation",
    ),
):
    _PROVIDER_REGISTRY.register_descriptor(_descriptor)
# The three name-keyed tables below are views of the descriptors above.
_PROVIDER_CATALOGS: Final = {
    item.provider_id: (item.catalog_filename, item.catalog_schema_versions)
    for item in _PROVIDER_REGISTRY.descriptors()
}
_ACCOUNT_FACTS: Final = {
    item.provider_id: item.account_facts for item in _PROVIDER_REGISTRY.descriptors()
}
_PROVIDER_SOURCE_SEGMENTS: Final = {
    item.provider_id: item.source_segment for item in _PROVIDER_REGISTRY.descriptors()
}


def provider_catalog_names() -> dict[str, str]:
    """Public view for spec builders: provider id -> catalog file name in a generation."""

    return {provider_id: item[0] for provider_id, item in _PROVIDER_CATALOGS.items()}


def _canonical_json_value_bytes(value: object) -> bytes:
    """Serialize any JSON value with the repository's canonical JSON settings."""

    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode("utf-8")


_DATA_CLASS_TARGET_FACT: Final = {
    "ACCOUNT_NAV": "nav_observations",
    "CAPITAL_ANCHOR": "capital_anchors",
    "POSITION": "positions",
    "TRANSACTION": "transactions",
    "EXTERNAL_FLOW": "flows",
    "CORPORATE_ACTION": "corporate_actions",
    "FINANCING_COST": "financing_cost_observations",
    "FINANCING_LIABILITY": "financing_liability_observations",
    "LEVERAGE_EXPOSURE": "leverage_exposure_observations",
    "PROVIDER_LIVE_RETURN": "provider_strategy_returns",
}
_TARGET_ADMISSION_FACT: Final = {
    "corporate_actions": "CORPORATE_ACTION",
    "capital_anchors": "CAPITAL_ANCHOR",
    "flows": "EXTERNAL_FLOW",
    "financing_cost_observations": "FINANCING_COST",
    "financing_liability_observations": "FINANCING_LIABILITY",
    "leverage_exposure_observations": "LEVERAGE_EXPOSURE",
    "nav_observations": "NAV_OBSERVATION",
    "positions": "POSITION",
    "provider_strategy_returns": (
        "P123_MANAGED_STRATEGY_PERFORMANCE_LEVEL_TO_RETURN_V1_CANDIDATE"
    ),
    "transactions": "TRANSACTION",
}
_DATA_CLASS_ADMISSION_FACT: Final = {
    "ACCOUNT_NAV": "NAV_OBSERVATION",
    "CAPITAL_ANCHOR": "CAPITAL_ANCHOR",
    "CORPORATE_ACTION": "CORPORATE_ACTION",
    "EXTERNAL_FLOW": "EXTERNAL_FLOW",
    "FINANCING_COST": "FINANCING_COST",
    "FINANCING_LIABILITY": "FINANCING_LIABILITY",
    "LEVERAGE_EXPOSURE": "LEVERAGE_EXPOSURE",
    "POSITION": "POSITION",
    "PROVIDER_LIVE_RETURN": (
        "P123_MANAGED_STRATEGY_PERFORMANCE_LEVEL_TO_RETURN_V1_CANDIDATE"
    ),
    "TRANSACTION": "TRANSACTION",
}
_SOURCE_FACT_TARGET: Final = {
    "account_activity": "capital_anchors",
    "subscription_details": "capital_anchors",
    "cash_flows": "flows",
    "corporate_actions": "corporate_actions",
    "flows": "flows",
    "financing_cost_observations": "financing_cost_observations",
    "financing_liability_observations": "financing_liability_observations",
    "leverage_exposure_observations": "leverage_exposure_observations",
    "nav_observations": "nav_observations",
    "positions": "positions",
    "transactions": "transactions",
}
# A provider-sourced product authority covers the precise layers its own rows
# carry: P123 publishes the model's record and the owner's copy in one file, and
# each row says which it is (MODEL_LIVE / COPY_RECORD), never PROVIDER_LIVE.
_SOURCE_LAYER_FAMILY: Final = {
    "PROVIDER_LIVE": frozenset({"PROVIDER_LIVE", "MODEL_LIVE", "COPY_RECORD"})
}
_MATRIXPORT: Final = "matrixport"
_QUANTBASE: Final = "quantbase"
# Provenance derives an account id from its tracker source alias (the bare
# institution name for an account without a label), exactly as below
# (``portfolio_provenance``); the CSV-derived providers are tracked as one
# account named for the provider, so no id is stored here.
_QUANTBASE_FUND_TITLE: Final = "Volatis Strategy"
_QUANTBASE_PRICEHISTORY: Final = (
    f"csv/dashboard_{_QUANTBASE_FUND_TITLE.replace(' ', '_')}_pricehistory.csv"
)


def _institution_account_id(institution: str) -> str:
    digest = hashlib.sha256(institution.encode("utf-8")).hexdigest()
    return f"account-{digest[:16]}"


_CSV_FACT_ACCOUNT: Final[dict[str, str]] = {
    provider_id: _institution_account_id(provider_id.capitalize())
    for provider_id in (_MATRIXPORT, _QUANTBASE)
}


def _quantbase_fund_id(rows: Sequence[Mapping[str, Any]]) -> str:
    """Return the fund the Quantbase dashboard series belongs to.

    Activity rows that name their fund (``fund_title``) bind the title of the
    ingested dashboard series to exactly one fund id; a capture that names no
    fund at all can only be bound when it touches a single fund.  Anything else
    fails closed rather than guessing.
    """
    titled = {
        str(row.get("fund") or "").strip()
        for row in rows
        if str(row.get("fund_title") or "").strip() == _QUANTBASE_FUND_TITLE
    }
    if any(str(row.get("fund_title") or "").strip() for row in rows):
        candidates = titled
    else:
        candidates = {str(row.get("fund") or "").strip() for row in rows}
    candidates.discard("")
    if len(candidates) != 1:
        raise ProviderLedgerError("QUANTBASE_FUND_IDENTITY_DIFFERS")
    return next(iter(candidates))


_SCHWAB_FLOW_KINDS: Final = frozenset(
    {
        "Bank Transfer",
        "Funds Received",
        "MoneyLink Deposit",
        "MoneyLink Transfer",
        "MoneyLink Adj",
        "Security Transfer",
        "Wire Sent",
    }
)
_NATIVE_LEVERAGE_OBSERVATION_FACTS: Final = frozenset(
    {
        "financing_cost_observations",
        "financing_liability_observations",
        "leverage_exposure_observations",
    }
)
_NATIVE_LEVERAGE_DATE_FIELDS: Final = (
    "effective_date",
    "event_date",
    "value_date",
    "as_of_date",
    "period_start",
    "period_end",
    "accounting_date",
    "settlement_date",
    "report_date",
)
_DATE_FIELDS: Final = (
    "as_of_date",
    "event_date",
    "effective_date",
    "nav_recognition_date",
)
_NAV_VALUE_BASIS_BY_PROVIDER: Final = {
    "ibkr": "ACCOUNT_TOTAL",
    "matrixport": "ACCOUNT_TOTAL",
    "quantbase": "STRATEGY_NAV",
    "schwab": "ACCOUNT_VALUE",
}
_NAV_SOURCE_SCHEMA_NAMES_BY_PROVIDER: Final = {
    "ibkr": frozenset({"activity-flex"}),
    "schwab": frozenset({"schwab-wch-historical-balance"}),
}
_NAV_SOURCE_ARTIFACT_IDS_BY_PROVIDER: Final = {
    "matrixport": frozenset(
        {"csv/daily_holdings.csv", "csv/daily_portfolio_totals.csv"}
    ),
    "quantbase": frozenset({f"source/{_QUANTBASE_PRICEHISTORY}"}),
}


class ProviderLedgerError(ValueError):
    """Provider-ledger input or projection violates the contract."""


def _load_json(path: Path, name: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ProviderLedgerError(f"{name} must be a regular file")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderLedgerError(f"{name} is not readable JSON") from exc
    if not isinstance(value, dict):
        raise ProviderLedgerError(f"{name} must be an object")
    return value


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProviderLedgerError(f"{name} must be an object")
    return value


def _strict(value: Mapping[str, Any], keys: set[str], name: str) -> None:
    if set(value) != keys:
        raise ProviderLedgerError(f"{name} keys differ")


def _objects(value: object, name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise ProviderLedgerError(f"{name} must contain objects")
    return list(value)


def _strings(value: object, name: str) -> list[str]:
    if not isinstance(value, list):
        raise ProviderLedgerError(f"{name} must be a list")
    rows = [_text(item, name) for item in value]
    if len(set(rows)) != len(rows):
        raise ProviderLedgerError(f"{name} must be unique")
    return rows


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProviderLedgerError(f"{name} must be non-empty text")
    return value.strip()


def _day(value: object, name: str) -> date:
    try:
        parsed = date.fromisoformat(_text(value, name))
    except ValueError as exc:
        raise ProviderLedgerError(f"{name} must be an ISO date") from exc
    return parsed


def _decimal(value: object, name: str) -> Decimal:
    try:
        parsed = Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError) as exc:
        raise ProviderLedgerError(f"{name} must be decimal") from exc
    if not parsed.is_finite():
        raise ProviderLedgerError(f"{name} must be finite")
    return parsed


def _observed_decimal(value: object, name: str) -> Decimal | None:
    if isinstance(value, Mapping):
        status = value.get("status")
        if status == "UNAVAILABLE":
            return None
        if status != "AVAILABLE" or value.get("value") is None:
            raise ProviderLedgerError(f"{name} observation is invalid")
        return _decimal(value["value"], name)
    if isinstance(value, str) and not value.strip():
        # A blank CSV cell is an absent observation (e.g. a provider-missing
        # day), not a zero and never a parse error.
        return None
    return _decimal(value, name)


def _quantbase_day(value: object, name: str) -> date:
    """Parse Quantbase's MM/DD/YYYY date format."""
    text = _text(value, name)
    try:
        parsed = datetime.strptime(text, "%m/%d/%Y").date()
    except ValueError as exc:
        raise ProviderLedgerError(f"{name} must be a Quantbase date") from exc
    return parsed


def _relative(value: object, name: str) -> Path:
    text = _text(value, name)
    portable = Path(text)
    if (
        portable.is_absolute()
        or "\\" in text
        or any(part in {"", ".", ".."} for part in portable.parts)
    ):
        raise ProviderLedgerError(f"{name} must be a portable relative path")
    return portable


_RUN_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _run_id(value: object, name: str) -> str:
    """Validate a provider run identifier before it joins a filesystem path."""
    text = _text(value, name)
    if not _RUN_ID.fullmatch(text) or ".." in text:
        raise ProviderLedgerError(f"{name} is not a safe run identifier")
    return text


def _exact_file(root: Path, relative: Path, name: str) -> Path:
    root = root.resolve()
    path = (root / relative).resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ProviderLedgerError(f"{name} escapes its configured root") from exc
    io_path = (
        Path(f"\\\\?\\{path}")
        if sys.platform == "win32" and not str(path).startswith("\\\\?\\")
        else path
    )
    if io_path.is_symlink() or not io_path.is_file():
        raise ProviderLedgerError(f"{name} must be a regular file")
    return io_path


def _verify_hash(path: Path, expected: object, name: str) -> tuple[str, int]:
    digest, size = hash_file(path)
    if digest != _text(expected, f"{name}.sha256"):
        raise ProviderLedgerError(f"{name} hash differs")
    return digest, size


def _manifest(
    path: Path, expected_hash: object, name: str
) -> tuple[GenerationManifest, str, int]:
    """Hash-verify then parse the SAME bytes — never reopen after hashing.

    Returns the manifest plus the digest and size of the verified buffer so
    callers never re-hash the file (a concurrent replacement must not let the
    parsed manifest and the recorded artifact describe different bytes)."""
    if path.is_symlink() or not path.is_file():
        raise ProviderLedgerError(f"{name} must be a regular file")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ProviderLedgerError(f"{name} is not readable") from exc
    digest = hashlib.sha256(content).hexdigest()
    if digest != _text(expected_hash, f"{name}.sha256"):
        raise ProviderLedgerError(f"{name} hash differs")
    try:
        manifest = GenerationManifest.from_json_bytes(content)
    except Exception as exc:
        raise ProviderLedgerError(f"{name} is not a valid generation manifest") from exc
    if manifest.verification is not VerificationStatus.VERIFIED:
        raise ProviderLedgerError(f"{name} is not VERIFIED")
    return manifest, digest, len(content)


def _find_manifest_artifact(
    manifest: GenerationManifest, artifact_id: str, name: str
) -> SourceArtifact:
    for artifact in manifest.artifacts:
        if artifact.artifact_id == artifact_id:
            return artifact
    raise ProviderLedgerError(f"{name} artifact is missing from the manifest")


def _read_csv_rows(path: Path, required: set[str], name: str) -> list[dict[str, str]]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ProviderLedgerError(f"{name} is not readable UTF-8 CSV") from exc
    return _parse_csv_rows(text, required, name)


def _parse_csv_rows(text: str, required: set[str], name: str) -> list[dict[str, str]]:
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if not required.issubset(reader.fieldnames or ()):
        raise ProviderLedgerError(f"{name} lacks required columns")
    rows = []
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ProviderLedgerError(f"{name} contains a malformed row")
        rows.append({str(key): str(value) for key, value in row.items()})
    return rows


def _verified_json(
    path: Path, expected: object, name: str
) -> tuple[dict[str, Any], str, int]:
    """Hash-verify then parse the SAME bytes — never reopen after hashing."""
    if path.is_symlink() or not path.is_file():
        raise ProviderLedgerError(f"{name} must be a regular file")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ProviderLedgerError(f"{name} is not readable") from exc
    digest = hashlib.sha256(content).hexdigest()
    if digest != _text(expected, f"{name}.sha256"):
        raise ProviderLedgerError(f"{name} hash differs")
    try:
        value = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderLedgerError(f"{name} is not readable JSON") from exc
    if not isinstance(value, dict):
        raise ProviderLedgerError(f"{name} must be an object")
    return value, digest, len(content)


def _verified_evidence_bytes(
    path: Path, expected: object, name: str
) -> tuple[bytes, str, int]:
    """Hash-verify one finality input before adapter-specific interpretation."""

    if path.is_symlink() or not path.is_file():
        raise ProviderLedgerError(f"{name} must be a regular file")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ProviderLedgerError(f"{name} is not readable") from exc
    digest = hashlib.sha256(content).hexdigest()
    if digest != _text(expected, f"{name}.sha256"):
        raise ProviderLedgerError(f"{name} hash differs")
    return content, digest, len(content)


def _absolute_path(value: object, name: str) -> Path:
    """Resolve one explicitly absolute, non-linked local source path."""

    path = Path(_text(value, name))
    if not path.is_absolute():
        raise ProviderLedgerError(f"{name} must be absolute")
    if path.is_symlink():
        raise ProviderLedgerError(f"{name} must not be linked")
    return path.resolve()


def _absolute_regular_path(value: object, name: str) -> Path:
    """Resolve one explicitly absolute, non-linked local evidence file."""

    resolved = _absolute_path(value, name)
    if resolved.is_symlink() or not resolved.is_file():
        raise ProviderLedgerError(f"{name} must be a regular file")
    return resolved


def _utc_timestamp(value: object, name: str) -> str:
    """Accept a timezone-aware UTC timestamp without assigning a timezone."""

    text = _text(value, name)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ProviderLedgerError(f"{name} is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        raise ProviderLedgerError(f"{name} must be timezone-aware UTC")
    return text


def _verified_csv_rows(
    path: Path, expected: object, required: set[str], name: str
) -> list[dict[str, str]]:
    """Hash-verify then parse the SAME bytes — never reopen after hashing."""
    if path.is_symlink() or not path.is_file():
        raise ProviderLedgerError(f"{name} is missing or linked")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ProviderLedgerError(f"{name} is not readable") from exc
    if hashlib.sha256(content).hexdigest() != _text(expected, f"{name}.sha256"):
        raise ProviderLedgerError(f"{name} hash differs")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ProviderLedgerError(f"{name} is not readable UTF-8 CSV") from exc
    return _parse_csv_rows(text, required, name)


def _mapped_strategy_for_account(
    account_id: str,
    day: date,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[str | None, str]:
    return _mapped_strategy(
        {"account_id": account_id, "as_of_date": day.isoformat()},
        accounts,
        strategies,
        assignments,
    )


def _matrixport_source_backed_usd_dates(
    manifest: GenerationManifest,
    run_root: Path,
) -> set[date]:
    """Return dates whose active holdings have source-backed USD values.

    ``strict_complete`` is a completeness flag produced by the Matrixport
    extractor.  It does not establish that a non-USD holding was converted by
    a provider-reported value or rate.  In particular, the retained Robuxio
    generation labels its USDT rows ``assumed_stablecoin_parity``.  Those rows
    remain native-currency source facts and cannot be promoted to USD NAV.
    """
    holdings_artifact_id = "csv/daily_holdings.csv"
    holdings_artifact = _find_manifest_artifact(
        manifest, holdings_artifact_id, "matrixport daily holdings"
    )
    holdings = _verified_csv_rows(
        _exact_file(run_root, Path(holdings_artifact_id), "matrixport daily holdings"),
        holdings_artifact.sha256,
        {
            "currency",
            "native_value",
            "share",
            "utc_date",
            "valuation_source",
            "value_usd_api_rate",
            "value_usd_api_reported",
            "value_usd_strict_component",
        },
        "matrixport daily holdings",
    )
    issues_artifact_id = "csv/valuation_quality_issues.csv"
    issues_artifact = _find_manifest_artifact(
        manifest, issues_artifact_id, "matrixport valuation quality issues"
    )
    issues = _verified_csv_rows(
        _exact_file(
            run_root,
            Path(issues_artifact_id),
            "matrixport valuation quality issues",
        ),
        issues_artifact.sha256,
        {"reason", "source_index", "source_table"},
        "matrixport valuation quality issues",
    )
    conflict_dates = {
        _day(row["source_index"], "matrixport valuation issue source_index")
        for row in issues
        if row.get("source_table") == "daily_holdings"
        and str(row.get("reason") or "").startswith("parity_fx_rate_conflict:")
    }
    by_day: dict[date, list[dict[str, str]]] = defaultdict(list)
    for row in holdings:
        day = _day(row.get("utc_date"), "matrixport daily holdings utc_date")
        share = _observed_decimal(row.get("share"), "matrixport daily holdings share")
        if share is None:
            raise ProviderLedgerError(
                "MATRIXPORT_ACCOUNT_COMPONENT_INVALID: active share is absent"
            )
        if share != 0:
            by_day[day].append(row)

    qualified: set[date] = set()
    for day, rows in by_day.items():
        if day in conflict_dates:
            continue
        supported = True
        for row in rows:
            valuation_source = str(row.get("valuation_source") or "")
            if valuation_source.startswith(("assumed_", "missing_")):
                supported = False
                break
            native_value = _observed_decimal(
                row.get("native_value"), "matrixport native holding value"
            )
            strict_value = _observed_decimal(
                row.get("value_usd_strict_component"),
                "matrixport strict USD holding value",
            )
            if native_value is None or strict_value is None:
                supported = False
                break
            currency = _text(row.get("currency"), "matrixport holding currency")
            if currency == "USD" and native_value == strict_value:
                continue
            reported_value = _observed_decimal(
                row.get("value_usd_api_reported"),
                "matrixport API-reported USD holding value",
            )
            if reported_value is not None and reported_value == strict_value:
                continue
            reported_rate = _observed_decimal(
                row.get("value_usd_api_rate"),
                "matrixport API-reported USD rate",
            )
            if (
                reported_rate is not None
                and reported_rate > 0
                and native_value * reported_rate == strict_value
            ):
                continue
            supported = False
            break
        if supported:
            qualified.add(day)
    return qualified


def _matrixport_daily_component_total(
    manifest: GenerationManifest,
    run_root: Path,
    boundary_date: date,
) -> Decimal:
    """Sum the hash-bound per-product components for one account-total date."""
    artifact_id = "csv/daily_holdings.csv"
    artifact = _find_manifest_artifact(
        manifest, artifact_id, "matrixport daily holdings"
    )
    path = _exact_file(run_root, Path(artifact_id), "matrixport daily holdings")
    rows = _verified_csv_rows(
        path,
        artifact.sha256,
        {"product_id", "share", "utc_date", "value_usd_strict_component"},
        "matrixport daily holdings",
    )
    total = Decimal()
    observed = False
    for row in rows:
        if _day(row.get("utc_date"), "matrixport daily holdings utc_date") != (
            boundary_date
        ):
            continue
        share = _observed_decimal(row.get("share"), "matrixport daily holdings share")
        if share is None:
            raise ProviderLedgerError(
                "MATRIXPORT_ACCOUNT_COMPONENT_INVALID: active share is absent"
            )
        if share == 0:
            continue
        value = _observed_decimal(
            row.get("value_usd_strict_component"),
            "matrixport daily holdings strict component",
        )
        if value is None:
            raise ProviderLedgerError(
                "MATRIXPORT_ACCOUNT_COMPONENT_UNAVAILABLE: active holding lacks "
                "a strict USD component"
            )
        total += value
        observed = True
    if not observed:
        raise ProviderLedgerError(
            "MATRIXPORT_ACCOUNT_COMPONENTS_UNAVAILABLE: no active daily holdings "
            "exist at the account-total boundary"
        )
    return total


def _admitted_fx_end(
    fx_rates: tuple[
        str,
        Mapping[tuple[str, date], Decimal],
        tuple[SourceArtifact, SourceArtifact],
    ],
) -> date:
    """Return the last date the contract-admitted FX generation converts.

    ``_portfolio_fx_rates`` proves complete daily coverage through the
    contract interval end, so the last rate date is that boundary.
    """

    rates = fx_rates[1]
    if not rates:
        raise ProviderLedgerError("portfolio FX has no admitted rate")
    return max(day for _currency, day in rates)


def _daily_fx_evidence(
    currency: str,
    day: date,
    fx_rates: tuple[
        str,
        Mapping[tuple[str, date], Decimal],
        tuple[SourceArtifact, SourceArtifact],
    ],
) -> dict[str, Any]:
    generation_id, rates, _artifacts = fx_rates
    rate = rates.get((currency, day))
    if rate is None or rate <= 0:
        raise ProviderLedgerError(
            f"portfolio FX lacks {currency}/USD on {day.isoformat()}"
        )
    return {
        "base_currency": "USD",
        "currency": currency,
        "date": day.isoformat(),
        "field": "Close",
        "generation_id": generation_id,
        "provider": "yahoo",
        "rate": format(rate, "f"),
        "source_artifact_id": "rates.csv",
        "timing": "UTC_DAILY_CLOSE",
    }


#: Provider conversion-rate evidence: the provider's own dated rate, not an independent one.
PROVIDER_CONVERSION_METHOD: Final = "PROVIDER_REPORTED_CONVERSION_RATE"


def _attach_provider_conversion_evidence(
    projections: Mapping[str, list[dict[str, Any]]],
    catalog: Mapping[str, Any],
    generation_id: str,
    provider_id: str,
) -> None:
    """Price an IBKR non-USD flow/transaction row with the statement's own rate.

    The IBKR generation publishes its daily conversion rate to the account base
    currency (USD for every account, checked) as ``fx_observations``.  A row gets
    the rate dated its own event date, labelled as the provider's, bound to the
    provider generation it came from.  Where the row also states the rate IBKR
    booked it at (``fx_rate_to_base``), the USD amount at that rate is carried as
    ``provider_usd_amount`` so the baseline can close the daily rate against it.
    A row with no observation for its currency and date stays unpriced.
    """

    base = {
        str(a.get("account_id")): a.get("base_currency")
        for a in _objects(catalog.get("accounts", []), "ibkr.accounts")
    }
    rates: dict[tuple[str, str], tuple[str, str]] = {}
    for obs in _objects(catalog.get("fx_observations", []), "ibkr.fx_observations"):
        if obs.get("to_currency") != "USD":
            continue
        key = (str(obs.get("from_currency")), str(obs.get("as_of_date")))
        rate = _observed_decimal(obs.get("rate"), "ibkr fx observation rate")
        if rate is None or rate <= 0:
            raise ProviderLedgerError("ibkr fx observation rate is invalid")
        text = format(rate, "f")
        prior = rates.get(key)
        if prior is not None and prior[0] != text:
            raise ProviderLedgerError("ibkr fx observations conflict on a day")
        rates[key] = (text, str(obs.get("source_artifact_id") or ""))
    for fact_type in ("flows", "transactions"):
        for row in projections.get(fact_type, ()):
            amount = row.get("amount")
            if (
                row.get("event_time_fx") is not None
                or not isinstance(amount, Mapping)
                or amount.get("status") != "AVAILABLE"
                or amount.get("currency") in (None, "USD")
                or base.get(str(row.get("account_id"))) != "USD"
            ):
                continue
            found = rates.get((str(amount["currency"]), str(row.get("event_date"))))
            if found is None:
                continue
            rate_text, artifact = found
            row["event_time_fx"] = {
                "base_currency": "USD",
                "currency": str(amount["currency"]),
                "date": str(row["event_date"]),
                "field": "ConversionRate",
                "generation_id": generation_id,
                "method": PROVIDER_CONVERSION_METHOD,
                "provider": provider_id,
                "rate": rate_text,
                "source_artifact_id": artifact or "ibkr-catalog.json",
                "timing": "PROVIDER_DAILY_CONVERSION_RATE",
            }
            booked = row.get("fx_rate_to_base")
            booked_rate = (
                _observed_decimal(booked, "ibkr fx_rate_to_base")
                if booked not in (None, "")
                else None
            )
            native = _observed_decimal(amount.get("value"), "ibkr native amount")
            if booked_rate is not None and booked_rate > 0 and native is not None:
                row["provider_usd_amount"] = {
                    "basis": "PROVIDER_FX_RATE_TO_BASE",
                    "currency": "USD",
                    "status": "AVAILABLE",
                    "value": format(native * booked_rate, "f"),
                }


def _excluded_source_row(
    findings: list[dict[str, Any]] | None,
    provider_id: str,
    fact_type: str,
    artifact_id: str,
    row: Mapping[str, Any],
    observed: date,
    cutoff: date,
    *,
    original_source_dates: Mapping[str, str] | None = None,
    status: str = "OUTSIDE_FINANCIAL_CUTOFF",
) -> None:
    """Retain the identity of a native row excluded before derivation.

    ``OUTSIDE_ADMITTED_FX_BOUNDARY`` records a native row inside the financial
    cutoff that has no contract-admitted USD conversion; its boundary is the
    admitted FX interval end.
    """
    if findings is None:
        return
    row_hash = hashlib.sha256(canonical_json_bytes(dict(row))).hexdigest()
    source_id = str(
        row.get("record_id")
        or row.get("transaction_id")
        or row.get("order_id")
        or row.get("id")
        or row.get("time")
        or row_hash
    )
    if status not in {"OUTSIDE_FINANCIAL_CUTOFF", "OUTSIDE_ADMITTED_FX_BOUNDARY"}:
        raise ProviderLedgerError("excluded source row status is unknown")
    finding: dict[str, Any] = {
        (
            "financial_cutoff"
            if status == "OUTSIDE_FINANCIAL_CUTOFF"
            else "fx_boundary"
        ): cutoff.isoformat(),
        "fact_type": fact_type,
        "original_record_id": source_id,
        "original_source_date": observed.isoformat(),
        "provider_id": provider_id,
        "record_id": f"{provider_id}:{source_id}",
        "source_artifact_id": artifact_id,
        "source_record_id": source_id,
        "source_row_sha256": row_hash,
        "status": status,
    }
    if original_source_dates is not None:
        finding["original_source_dates"] = dict(original_source_dates)
    if finding not in findings:
        findings.append(finding)


def _matrixport_daily_fx_totals(
    manifest: GenerationManifest,
    run_root: Path,
    fx_rates: tuple[
        str,
        Mapping[tuple[str, date], Decimal],
        tuple[SourceArtifact, SourceArtifact],
    ],
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> dict[date, tuple[Decimal, list[dict[str, Any]]]]:
    """Convert every active native holding using its exact daily Close."""

    artifact_id = "csv/daily_holdings.csv"
    artifact = _find_manifest_artifact(
        manifest, artifact_id, "matrixport daily holdings"
    )
    rows = _verified_csv_rows(
        _exact_file(run_root, Path(artifact_id), "matrixport daily holdings"),
        artifact.sha256,
        {"currency", "native_value", "share", "utc_date"},
        "matrixport daily holdings",
    )
    totals: dict[date, Decimal] = defaultdict(Decimal)
    evidence: dict[date, dict[str, dict[str, Any]]] = defaultdict(dict)
    incomplete_days: set[date] = set()
    fx_end = _admitted_fx_end(fx_rates)
    unconverted: list[tuple[date, str]] = []
    with localcontext() as context:
        context.prec = 80
        for row in rows:
            day = _day(row.get("utc_date"), "matrixport daily holdings utc_date")
            if financial_cutoff is not None and day > financial_cutoff:
                _excluded_source_row(
                    cutoff_findings,
                    "matrixport",
                    "nav_observations",
                    artifact_id,
                    row,
                    day,
                    financial_cutoff,
                )
                continue
            share = _observed_decimal(
                row.get("share"), "matrixport daily holdings share"
            )
            if share is None:
                raise ProviderLedgerError(
                    "MATRIXPORT_ACCOUNT_COMPONENT_INVALID: active share is absent"
                )
            if share == 0:
                # An inactive zero-share row holds nothing to convert, so the
                # FX boundary does not disposition it.
                continue
            native = _observed_decimal(
                row.get("native_value"), "matrixport native holding value"
            )
            if native is None:
                # A row without a native value holds no observation to
                # convert, and none to retain past the FX boundary.
                incomplete_days.add(day)
                continue
            if day > fx_end:
                # The contract admits USD conversion only through its FX
                # interval end: no USD value exists for a later active row.
                # The finding is the raw-observation coverage evidence
                # downstream reports key on, so it is retained only for a
                # row that carries a native value: its date always
                # corresponds to an observation that actually exists.
                unconverted.append((day, str(row.get("currency") or "")))
                _excluded_source_row(
                    cutoff_findings,
                    "matrixport",
                    "nav_observations",
                    artifact_id,
                    row,
                    day,
                    fx_end,
                    status="OUTSIDE_ADMITTED_FX_BOUNDARY",
                )
                continue
            currency = _text(row.get("currency"), "matrixport holding currency")
            if currency == "USD":
                totals[day] += native
                continue
            fx = _daily_fx_evidence(currency, day, fx_rates)
            totals[day] += native * Decimal(str(fx["rate"]))
            evidence[day][currency] = fx
    for day in incomplete_days:
        totals.pop(day, None)
        evidence.pop(day, None)
    if not totals:
        if unconverted:
            day, currency = min(unconverted)
            raise ProviderLedgerError(
                f"portfolio FX lacks {currency}/USD on {day.isoformat()}"
            )
        raise ProviderLedgerError(
            "MATRIXPORT_ACCOUNT_COMPONENTS_UNAVAILABLE: no active daily holdings exist"
        )
    return {
        day: (
            total,
            [evidence[day][currency] for currency in sorted(evidence[day])],
        )
        for day, total in totals.items()
    }


def _matrixport_daily_native_totals(
    manifest: GenerationManifest,
    run_root: Path,
    financial_cutoff: date | None = None,
) -> dict[date, dict[str, Decimal]]:
    """Total each day's active native holdings in their own currency.

    The owner-selected FX total proves the account's USD value.  Proving that
    one subscription funded the whole account has to happen in the currency the
    subscription was denominated in, where the comparison is exact and no rate
    stands between the two figures.
    """

    artifact_id = "csv/daily_holdings.csv"
    artifact = _find_manifest_artifact(
        manifest, artifact_id, "matrixport daily holdings"
    )
    rows = _verified_csv_rows(
        _exact_file(run_root, Path(artifact_id), "matrixport daily holdings"),
        artifact.sha256,
        {"currency", "native_value", "share", "utc_date"},
        "matrixport daily holdings",
    )
    totals: dict[date, dict[str, Decimal]] = defaultdict(dict)
    incomplete_days: set[date] = set()
    with localcontext() as context:
        context.prec = 80
        for row in rows:
            day = _day(row.get("utc_date"), "matrixport daily holdings utc_date")
            if financial_cutoff is not None and day > financial_cutoff:
                continue
            share = _observed_decimal(
                row.get("share"), "matrixport daily holdings share"
            )
            if share is None:
                raise ProviderLedgerError(
                    "MATRIXPORT_ACCOUNT_COMPONENT_INVALID: active share is absent"
                )
            if share == 0:
                continue
            native = _observed_decimal(
                row.get("native_value"), "matrixport native holding value"
            )
            if native is None:
                incomplete_days.add(day)
                continue
            currency = _text(row.get("currency"), "matrixport holding currency")
            totals[day][currency] = totals[day].get(currency, Decimal(0)) + native
    for day in incomplete_days:
        totals.pop(day, None)
    return dict(totals)


def _matrixport_flows(
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    fx_rates: tuple[
        str,
        Mapping[tuple[str, date], Decimal],
        tuple[SourceArtifact, SourceArtifact],
    ],
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Project confirmed wallet deposits and withdrawals in their native units."""

    account_id = _CSV_FACT_ACCOUNT[_MATRIXPORT]
    if account_id not in accounts:
        raise ProviderLedgerError("matrixport wallet account is unknown")
    source_run_id = _run_id(catalog.get("source_run_id"), "matrixport.source_run_id")
    run_root = root / "output" / source_run_id
    datasets = (
        ("csv/wallet_deposits.csv", Decimal("1")),
        ("csv/wallet_withdrawals.csv", Decimal("-1")),
    )
    projected: list[dict[str, Any]] = []
    seen: dict[str, str] = {}
    for artifact_id, sign in datasets:
        artifacts = [
            artifact
            for artifact in manifest.artifacts
            if artifact.artifact_id == artifact_id
        ]
        if not artifacts:
            continue
        rows = _verified_csv_rows(
            _exact_file(run_root, Path(artifact_id), f"matrixport {artifact_id}"),
            artifacts[0].sha256,
            {"amount", "created_at_utc", "currency", "state", "transaction_id"},
            f"matrixport {artifact_id}",
        )
        for row in rows:
            if str(row.get("state") or "").lower() not in {
                "completed",
                "confirmed",
                "success",
            }:
                continue
            source_id = _text(row.get("transaction_id"), "matrixport transaction_id")
            row_sha256 = hashlib.sha256(canonical_json_bytes(dict(row))).hexdigest()
            duplicate = seen.get(source_id)
            if duplicate is not None:
                if duplicate != row_sha256:
                    raise ProviderLedgerError(
                        "conflicting duplicate Matrixport wallet transaction"
                    )
                continue
            seen[source_id] = row_sha256
            amount = _observed_decimal(row.get("amount"), "matrixport wallet amount")
            if amount is None or amount <= 0:
                raise ProviderLedgerError("matrixport wallet amount is invalid")
            try:
                timestamp = datetime.fromisoformat(
                    _text(
                        row.get("created_at_utc"),
                        "matrixport wallet created_at_utc",
                    ).replace("Z", "+00:00")
                )
            except ValueError as exc:
                raise ProviderLedgerError(
                    "matrixport wallet timestamp is invalid"
                ) from exc
            if (
                timestamp.tzinfo is None
                or timestamp.utcoffset() is None
                or timestamp.utcoffset() != timedelta(0)
            ):
                raise ProviderLedgerError("matrixport wallet timestamp is not UTC")
            if financial_cutoff is not None and timestamp.date() > financial_cutoff:
                _excluded_source_row(
                    cutoff_findings,
                    "matrixport",
                    "flows",
                    artifact_id,
                    row,
                    timestamp.date(),
                    financial_cutoff,
                )
                continue
            currency = _text(row.get("currency"), "matrixport wallet currency")
            if timestamp.date() > _admitted_fx_end(fx_rates):
                # A wallet flow the admitted FX cannot value fails closed like
                # the anchor path: an unvalued movement is never a silently
                # dropped flow, whatever its currency.
                raise ProviderLedgerError(
                    "portfolio FX lacks "
                    f"{currency}/USD on {timestamp.date().isoformat()}"
                )
            signed = amount * sign
            projected.append(
                {
                    "account_id": account_id,
                    "amount": {
                        "currency": currency,
                        "status": "AVAILABLE",
                        "value": format(signed.normalize(), "f"),
                    },
                    "capital_disposition": "EXTERNAL_CAPITAL",
                    "event_date": timestamp.date().isoformat(),
                    "event_time_fx": _daily_fx_evidence(
                        currency, timestamp.date(), fx_rates
                    ),
                    "event_timestamp": timestamp.isoformat(),
                    "evidence_layer": "ACCOUNT_LIVE",
                    "flow_type": "DEPOSIT_OR_WITHDRAWAL",
                    "generation_id": generation_id,
                    "mapping_basis": "CONFIRMED_MATRIXPORT_WALLET_HISTORY_NATIVE",
                    "mapping_status": "UNMAPPED",
                    "provider_account_scope": "ACCOUNT_ONLY",
                    "provider_id": "matrixport",
                    "record_id": f"matrixport-flow:{source_id}",
                    "source_artifact_id": artifact_id,
                    "source_record_id": source_id,
                    "source_row_sha256": row_sha256,
                    "strategy_id": None,
                }
            )
    projected.sort(key=lambda row: (str(row["event_timestamp"]), str(row["record_id"])))
    return projected


def _matrixport_nav_observations(
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    fx_rates: tuple[
        str,
        Mapping[tuple[str, date], Decimal],
        tuple[SourceArtifact, SourceArtifact],
    ]
    | None = None,
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Admit Matrixport daily portfolio totals as account NAV observations."""
    account_id = _CSV_FACT_ACCOUNT[_MATRIXPORT]
    source_run_id = _run_id(catalog.get("source_run_id"), "matrixport.source_run_id")
    run_root = root / "output" / source_run_id
    if fx_rates is not None:
        daily_totals = _matrixport_daily_fx_totals(
            manifest, run_root, fx_rates, financial_cutoff, cutoff_findings
        )
        snapshot_date = _day(
            catalog.get("observed_boundary_date"),
            "matrixport observed_boundary_date",
        )
        expected_snapshot = min(
            snapshot_date,
            financial_cutoff if financial_cutoff is not None else snapshot_date,
            _admitted_fx_end(fx_rates),
        )
        if max(daily_totals) != expected_snapshot:
            raise ProviderLedgerError(
                "MATRIXPORT_ACCOUNT_SNAPSHOT_DATE_MISMATCH: latest native holding "
                "is not aligned with the declared boundary"
            )
        fx_observations: list[dict[str, Any]] = []
        for day, (daily_value, valuation_fx) in sorted(daily_totals.items()):
            if daily_value <= 0:
                continue
            strategy_id, mapping_status = _mapped_strategy_for_account(
                account_id, day, accounts, strategies, assignments
            )
            source_id = day.isoformat()
            wrapped = {
                "currency": "USD",
                "status": "AVAILABLE",
                "value": format(daily_value.normalize(), "f"),
            }
            fx_observations.append(
                {
                    "account_id": account_id,
                    "as_of_date": source_id,
                    "component_source_artifact_id": "csv/daily_holdings.csv",
                    "evidence_layer": "ACCOUNT_LIVE",
                    "generation_id": generation_id,
                    "mapping_status": mapping_status,
                    "market_value": dict(wrapped),
                    "nav": dict(wrapped),
                    "provider_id": "matrixport",
                    "record_id": f"matrixport:{source_id}",
                    "source_artifact_id": "csv/daily_holdings.csv",
                    "source_record_id": source_id,
                    "strategy_id": strategy_id,
                    "valuation_fx": valuation_fx,
                    "value_basis": "ACCOUNT_TOTAL",
                }
            )
        return fx_observations
    artifact_id = "csv/daily_portfolio_totals.csv"
    artifact = _find_manifest_artifact(
        manifest, artifact_id, "matrixport daily portfolio totals"
    )
    path = _exact_file(
        run_root,
        Path(artifact_id),
        "matrixport daily portfolio totals",
    )
    rows = _verified_csv_rows(
        path,
        artifact.sha256,
        {
            "portfolio_value_usd_observed",
            "portfolio_value_usd_strict",
            "strict_complete",
            "utc_date",
        },
        "matrixport daily portfolio totals",
    )
    source_backed_dates = _matrixport_source_backed_usd_dates(manifest, run_root)
    observations: list[dict[str, Any]] = []
    for row in rows:
        day = _day(row["utc_date"], "matrixport portfolio utc_date")
        if financial_cutoff is not None and day > financial_cutoff:
            _excluded_source_row(
                cutoff_findings,
                "matrixport",
                "nav_observations",
                artifact_id,
                row,
                day,
                financial_cutoff,
            )
            continue
        if row.get("strict_complete") != "true":
            # A partial sum over products with missing NAV/FX evidence is not
            # an authoritative portfolio total: never admit it as an account
            # NAV observation (it would fabricate a drawdown).
            continue
        value = _observed_decimal(
            row.get("portfolio_value_usd_observed"),
            "matrixport portfolio_value_usd_observed",
        )
        strict_value = _observed_decimal(
            row.get("portfolio_value_usd_strict"),
            "matrixport portfolio_value_usd_strict",
        )
        if value is None or strict_value is None or value != strict_value:
            raise ProviderLedgerError(
                "MATRIXPORT_ACCOUNT_TOTAL_STRICT_MISMATCH: a strict-complete row "
                "has absent or inconsistent observed and strict totals"
            )
        if value <= 0:
            # A non-positive total is not a plausible portfolio NAV.
            continue
        if day not in source_backed_dates:
            continue
        strategy_id, mapping_status = _mapped_strategy_for_account(
            account_id, day, accounts, strategies, assignments
        )
        source_id = day.isoformat()
        # The ledger contract wraps observed money as {currency, status,
        # value} — the shape every catalog provider emits and downstream
        # readers (report, baseline) require.
        wrapped = {
            "currency": "USD",
            "status": "AVAILABLE",
            "value": row["portfolio_value_usd_observed"],
        }
        observations.append(
            {
                "account_id": account_id,
                "as_of_date": source_id,
                "evidence_layer": "ACCOUNT_LIVE",
                "generation_id": generation_id,
                "mapping_status": mapping_status,
                "market_value": dict(wrapped),
                "nav": dict(wrapped),
                "provider_id": "matrixport",
                "record_id": f"matrixport:{source_id}",
                "source_artifact_id": artifact_id,
                "source_record_id": source_id,
                "strategy_id": strategy_id,
                "value_basis": "ACCOUNT_TOTAL",
            }
        )
    if observations:
        observation_dates: set[str] = set()
        for observation in observations:
            observation_date = str(observation["as_of_date"])
            if observation_date in observation_dates:
                raise ProviderLedgerError(
                    "MATRIXPORT_ACCOUNT_TOTAL_DUPLICATE_DATE: more than one "
                    "strict account total exists for a date"
                )
            observation_dates.add(observation_date)
        snapshot_date = _day(
            catalog.get("observed_boundary_date"),
            "matrixport observed_boundary_date",
        )
        latest = max(observations, key=lambda item: str(item["as_of_date"]))
        expected_snapshot = (
            min(snapshot_date, financial_cutoff)
            if financial_cutoff is not None
            else snapshot_date
        )
        if latest["as_of_date"] != expected_snapshot.isoformat():
            raise ProviderLedgerError(
                "MATRIXPORT_ACCOUNT_SNAPSHOT_DATE_MISMATCH: latest strict "
                "account total is not aligned with the daily-holdings boundary"
            )
        component_total = _matrixport_daily_component_total(
            manifest, run_root, expected_snapshot
        )
        latest_total = _observed_decimal(
            latest["nav"], "matrixport latest account total"
        )
        if latest_total is None:
            raise ProviderLedgerError(
                "MATRIXPORT_ACCOUNT_TOTAL_UNAVAILABLE: latest total is absent"
            )
        # This is the producer's exact roll-up identity, not a return or jump
        # cap: a strict account total is the sum of the same-date active
        # holdings' strict USD components.
        if latest_total != component_total:
            raise ProviderLedgerError(
                "MATRIXPORT_ACCOUNT_TOTAL_BASIS_MISMATCH: latest account total "
                "does not equal its hash-bound daily holding components"
            )
    return observations


def _security_id(product_id: str) -> str:
    return (
        "security-matrixport-"
        + hashlib.sha256(product_id.encode("utf-8")).hexdigest()[:24]
    )


def _product_name(names: Mapping[str, str], product_id: str) -> str:
    try:
        return names[product_id]
    except KeyError as exc:
        raise ProviderLedgerError(
            f"MATRIXPORT_POSITIONS_PRODUCT_UNNAMED: no product record for {product_id}"
        ) from exc


# Closure between a day's position rows and the same day's account NAV: both are built from the
# same hash-bound daily_holdings.csv rows and the same admitted daily FX, so they must agree to
# the cent; a difference beyond this half cent is a builder or source defect and is refused.
MATRIXPORT_POSITIONS_NAV_TOLERANCE_USD: Final = Decimal("0.005")
# The API-reported current holding value is an independent endpoint; it need not equal the derived
# value to the cent (the real run differs by well under 1%) but a gross difference (a consistent
# NAV forgery) is refused.
MATRIXPORT_POSITIONS_API_VALUE_TOLERANCE: Final = Decimal("0.02")


def _matrixport_positions(
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    fx_rates: tuple[
        str,
        Mapping[tuple[str, date], Decimal],
        tuple[SourceArtifact, SourceArtifact],
    ]
    | None = None,
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Admit Matrixport's daily NAV-share holding rows as account positions.

    One row per day and product from ``csv/daily_holdings.csv`` (the account holds a single
    NAV-share product valued in USDT): ``quantity`` is the share count, ``market_value`` the
    native value converted with the admitted daily FX, the same conversion the account NAV
    uses.  Positions exist only on the contract-FX path that admits the USD NAV.  Every day
    that has a NAV observation must close against its position rows to within
    ``MATRIXPORT_POSITIONS_NAV_TOLERANCE_USD`` or the build refuses.

    What is checked (and what is not).  ``native_value`` is derived as share x unit NAV and the
    published NAV in csv/nav_daily.csv is the same endpoint's value, so the per-day NAV
    comparison is a CONSISTENCY check (``CONSISTENT_WITH_PUBLISHED_NAV``), not an independent
    valuation: it catches inconsistent edits, not a consistent forgery.  The only quantity the
    daily files cannot derive from each other is the share count, so it is anchored to the
    API-reported holding (``csv/holdings.csv`` shares) and the reconciled subscription events
    (``csv/holding_reconciliation.csv``): the last day's share must equal both, with no
    unexplained opening share.  The API-reported current value (``holding_balance``) is carried
    as ``api_reported_value_gap_usd`` on the last row (disclosed, not a refusal).  A day with no
    ``nav_daily`` row and a native value is refused (``MATRIXPORT_POSITIONS_NAV_DAILY_ABSENT``);
    an active day with no native value (a provider gap) is typed ``NATIVE_VALUE_ABSENT``
    (``UNAVAILABLE``), more than max(3, 1% of days) of them is refused, as are unexplained calendar gaps
    (including a tail short of the declared boundary), a NAV day without positions and the
    reverse, and an API holding value that differs from the last derived value by over 2%.
    ``symbol`` is the product name from ``csv/holdings.csv`` (the unit is the share).

    Scope, stated plainly: the SHARE series is checked on every day against the cumulative
    subscription/redemption events of ``csv/position_events.csv`` (events are extractor-derived
    and NOT independent of the extractor: only their total is tied to the API holding, so a
    consistent rewrite of holdings and events that preserves the total is not detected), and the
    first held day must be the first event day.
    The VALUE is checked per day only for consistency with the published unit NAV, and against
    the API-reported holding value on the LAST day only (2%); there is no independent per-day
    value source, so a value scaled under 2% consistently across all days is not detected.
    """

    if fx_rates is None:
        return []
    account_id = _CSV_FACT_ACCOUNT[_MATRIXPORT]
    source_run_id = _run_id(catalog.get("source_run_id"), "matrixport.source_run_id")
    run_root = root / "output" / source_run_id
    artifact_id = "csv/daily_holdings.csv"
    artifact = _find_manifest_artifact(
        manifest, artifact_id, "matrixport daily holdings"
    )
    rows = _verified_csv_rows(
        _exact_file(run_root, Path(artifact_id), "matrixport daily holdings"),
        artifact.sha256,
        {"currency", "native_value", "nav", "product_id", "share", "utc_date"},
        "matrixport daily holdings",
    )
    nav_artifact = _find_manifest_artifact(
        manifest, "csv/nav_daily.csv", "matrixport published unit NAV"
    )
    published_nav: dict[tuple[str, date], Decimal] = {}
    for nav_row in _verified_csv_rows(
        _exact_file(
            run_root, Path("csv/nav_daily.csv"), "matrixport published unit NAV"
        ),
        nav_artifact.sha256,
        {"day_timestamp_utc", "nav", "product_id"},
        "matrixport published unit NAV",
    ):
        published = _observed_decimal(nav_row.get("nav"), "matrixport published nav")
        if published is None:
            continue
        published_nav[
            (
                _text(nav_row.get("product_id"), "matrixport nav product_id"),
                _day(
                    str(nav_row.get("day_timestamp_utc"))[:10],
                    "matrixport nav_daily day",
                ),
            )
        ] = published
    holding_rows = _verified_csv_rows(
        _exact_file(run_root, Path("csv/holdings.csv"), "matrixport holdings"),
        _find_manifest_artifact(
            manifest, "csv/holdings.csv", "matrixport holdings"
        ).sha256,
        {"display_name", "holding_balance", "product_id", "shares"},
        "matrixport holdings",
    )
    reconciliation_rows = _verified_csv_rows(
        _exact_file(
            run_root,
            Path("csv/holding_reconciliation.csv"),
            "matrixport holding reconciliation",
        ),
        _find_manifest_artifact(
            manifest,
            "csv/holding_reconciliation.csv",
            "matrixport holding reconciliation",
        ).sha256,
        {
            "current_share",
            "event_share_sum",
            "product_id",
            "unexplained_opening_share",
        },
        "matrixport holding reconciliation",
    )
    event_rows = _verified_csv_rows(
        _exact_file(
            run_root, Path("csv/position_events.csv"), "matrixport position events"
        ),
        _find_manifest_artifact(
            manifest, "csv/position_events.csv", "matrixport position events"
        ).sha256,
        {"product_id", "share_delta", "utc_date"},
        "matrixport position events",
    )
    events: dict[str, list[tuple[date, Decimal]]] = defaultdict(list)
    for event in event_rows:
        delta = _observed_decimal(event.get("share_delta"), "matrixport share_delta")
        if delta is None:
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_SHARE_ANCHOR: a position event has no share delta"
            )
        events[_text(event.get("product_id"), "matrixport event product_id")].append(
            (_day(event.get("utc_date"), "matrixport event utc_date"), delta)
        )
    day_share: dict[tuple[str, date], Decimal] = {}
    product_names: dict[str, str] = {}
    api_share: dict[str, Decimal] = {}
    api_value: dict[str, Decimal] = {}
    for holding in holding_rows:
        key = _text(holding.get("product_id"), "matrixport holdings product_id")
        try:
            names = json.loads(str(holding.get("display_name")))
            name = next(str(n["text"]) for n in names if n.get("language") == "en-US")
        except (ValueError, StopIteration, TypeError, KeyError) as exc:
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_PRODUCT_UNNAMED: holdings.csv has no en-US "
                f"display_name for product {key}"
            ) from exc
        product_names[key] = name
        shares_value = _observed_decimal(holding.get("shares"), "matrixport api share")
        balance_value = _observed_decimal(
            holding.get("holding_balance"), "matrixport api holding balance"
        )
        if shares_value is None or balance_value is None:
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_API_ANCHOR_ABSENT: holdings.csv has no API "
                f"share or balance for product {key}"
            )
        api_share[key], api_value[key] = shares_value, balance_value
    for rec in reconciliation_rows:
        key = _text(rec.get("product_id"), "matrixport reconciliation product_id")
        current = _observed_decimal(
            rec.get("current_share"), "matrixport current_share"
        )
        event_sum = _observed_decimal(
            rec.get("event_share_sum"), "matrixport event_share"
        )
        opening = _observed_decimal(
            rec.get("unexplained_opening_share"), "matrixport opening share"
        )
        if (
            current is None
            or event_sum is None
            or opening is None
            or current != event_sum
            or opening != 0
            or current != api_share.get(key)
        ):
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_SHARE_ANCHOR: the API share, the reconciled "
                f"event shares and the opening share disagree for product {key}"
            )
    fx_end = _admitted_fx_end(fx_rates)
    positions: list[dict[str, Any]] = []
    totals: dict[date, Decimal] = defaultdict(Decimal)
    independent: dict[date, Decimal] = defaultdict(Decimal)
    last_row: dict[str, tuple[date, Decimal, Decimal]] = {}
    unclosed: set[date] = set()
    native_absent: set[date] = set()
    held_days: set[tuple[str, date]] = set()
    active_days: set[date] = set()
    seen: set[tuple[date, str]] = set()
    with localcontext() as context:
        context.prec = 80
        for row in rows:
            day = _day(row.get("utc_date"), "matrixport daily holdings utc_date")
            if financial_cutoff is not None and day > financial_cutoff:
                continue
            held_days.add(
                (_text(row.get("product_id"), "matrixport holding product_id"), day)
            )
            share = _observed_decimal(
                row.get("share"), "matrixport daily holdings share"
            )
            if share is None:
                raise ProviderLedgerError(
                    "MATRIXPORT_ACCOUNT_COMPONENT_INVALID: active share is absent"
                )
            if share == 0:
                continue
            native = _observed_decimal(
                row.get("native_value"), "matrixport native holding value"
            )
            if day > fx_end:
                # No admitted USD conversion: outside the position window.
                continue
            product_id = _text(row.get("product_id"), "matrixport holding product_id")
            active_days.add(day)
            day_share[(product_id, day)] = share
            if native is None:
                # Active share but no native value: the NAV builder has no day here either.
                # The position is typed UNAVAILABLE (never dropped, never valued).
                native_absent.add(day)
                strategy_id, mapping_status = _mapped_strategy_for_account(
                    account_id, day, accounts, strategies, assignments
                )
                source_id = f"{day.isoformat()}:{product_id}"
                positions.append(
                    {
                        "account_id": account_id,
                        "as_of_date": day.isoformat(),
                        "closure_status": "NATIVE_VALUE_ABSENT",
                        "evidence_layer": "ACCOUNT_LIVE",
                        "generation_id": generation_id,
                        "mapping_status": mapping_status,
                        "market_value": {
                            "currency": "USD",
                            "status": "UNAVAILABLE",
                            "value": None,
                        },
                        "provider_id": _MATRIXPORT,
                        "quantity": format(share.normalize(), "f"),
                        "record_id": f"matrixport:position:{source_id}",
                        "security_id": "security-matrixport-"
                        + hashlib.sha256(product_id.encode("utf-8")).hexdigest()[:24],
                        "source_artifact_id": artifact_id,
                        "source_record_id": source_id,
                        "strategy_id": strategy_id,
                        "symbol": _product_name(product_names, product_id),
                        "value_basis": "NAV_SHARE_PRODUCT",
                    }
                )
                continue
            if (day, product_id) in seen:
                raise ProviderLedgerError(
                    "MATRIXPORT_POSITIONS_DUPLICATE: more than one holding row exists "
                    "for a product and date"
                )
            seen.add((day, product_id))
            currency = _text(row.get("currency"), "matrixport holding currency")
            unit_nav = _observed_decimal(row.get("nav"), "matrixport holding unit nav")
            if unit_nav is None:
                raise ProviderLedgerError(
                    "MATRIXPORT_POSITIONS_UNIT_NAV_ABSENT: an active holding has no "
                    f"unit NAV on {day.isoformat()}"
                )
            if currency == "USD":
                rate, fx_evidence = Decimal(1), []
            else:
                fx = _daily_fx_evidence(currency, day, fx_rates)
                rate, fx_evidence = Decimal(str(fx["rate"])), [fx]
            value = share * unit_nav * rate
            totals[day] += value
            if product_id not in last_row or day > last_row[product_id][0]:
                last_row[product_id] = (day, share, value)
            published = published_nav.get((product_id, day))
            if published is None:
                unclosed.add(day)
            else:
                independent[day] += share * published * rate
            strategy_id, mapping_status = _mapped_strategy_for_account(
                account_id, day, accounts, strategies, assignments
            )
            source_id = f"{day.isoformat()}:{product_id}"
            positions.append(
                {
                    "account_id": account_id,
                    "as_of_date": day.isoformat(),
                    "evidence_layer": "ACCOUNT_LIVE",
                    "generation_id": generation_id,
                    "mapping_status": mapping_status,
                    "market_value": {
                        "currency": "USD",
                        "status": "AVAILABLE",
                        "value": format(value.normalize(), "f"),
                    },
                    "closure_status": "CONSISTENT_WITH_PUBLISHED_NAV",
                    "native_value": {
                        "currency": currency,
                        "status": "AVAILABLE",
                        "value": format(native.normalize(), "f"),
                    },
                    "provider_id": _MATRIXPORT,
                    "quantity": format(share.normalize(), "f"),
                    "unit_nav": format(unit_nav.normalize(), "f"),
                    "record_id": f"matrixport:position:{source_id}",
                    "security_id": "security-matrixport-"
                    + hashlib.sha256(product_id.encode("utf-8")).hexdigest()[:24],
                    "source_artifact_id": artifact_id,
                    "source_record_id": source_id,
                    "strategy_id": strategy_id,
                    "symbol": _product_name(product_names, product_id),
                    "valuation_fx": fx_evidence,
                    "value_basis": "NAV_SHARE_PRODUCT",
                }
            )
    for (key, day), share_on_day in sorted(day_share.items()):
        cumulative = sum(
            (delta for event_day, delta in events.get(key, []) if event_day <= day),
            Decimal(0),
        )
        if share_on_day != cumulative:
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_SHARE_ANCHOR: the share on "
                f"{day.isoformat()} differs from the cumulative subscription events"
            )
    for key in {key for (key, _day_value) in day_share}:
        first_event = min(
            (event_day for event_day, delta in events.get(key, []) if delta > 0),
            default=None,
        )
        first_held = min(day for (k, day) in day_share if k == key)
        if first_event is None or first_held != first_event:
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_GAP: the first held day "
                f"{first_held.isoformat()} is not the first subscription event day"
            )
    for key, (last_day, last_share, last_value) in last_row.items():
        if last_share != api_share.get(key):
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_SHARE_ANCHOR: the last position share on "
                f"{last_day.isoformat()} differs from the API-reported holding"
            )
        for row_out in reversed(positions):
            if row_out["security_id"] == _security_id(key) and (
                row_out["as_of_date"] == last_day.isoformat()
            ):
                row_out["api_reported_value_gap_usd"] = format(
                    (api_value[key] - last_value).normalize(), "f"
                )
                break
        if api_value[key] != 0 and (
            abs(api_value[key] - last_value) / abs(api_value[key])
            > MATRIXPORT_POSITIONS_API_VALUE_TOLERANCE
        ):
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_API_VALUE_ANCHOR: the last derived value differs "
                f"from the API-reported holding value by over "
                f"{MATRIXPORT_POSITIONS_API_VALUE_TOLERANCE:.0%}"
            )
    if unclosed:
        raise ProviderLedgerError(
            "MATRIXPORT_POSITIONS_NAV_DAILY_ABSENT: valued days with no published unit "
            "NAV: " + ", ".join(d.isoformat() for d in sorted(unclosed))
        )
    typed = sum(
        1
        for row_out in positions
        if row_out["closure_status"] != "CONSISTENT_WITH_PUBLISHED_NAV"
    )
    if typed > max(3, len(positions) // 100):
        raise ProviderLedgerError(
            "MATRIXPORT_POSITIONS_TOO_MANY_GAPS: more provider-gap position days "
            f"than the allowance (3 or 1%): {typed} of {len(positions)}"
        )
    navs = _matrixport_nav_observations(
        generation_id,
        manifest,
        catalog,
        root,
        accounts,
        strategies,
        assignments,
        fx_rates=fx_rates,
        financial_cutoff=financial_cutoff,
        cutoff_findings=None,
    )
    nav_days: dict[date, Decimal] = {}
    for observation in navs:
        nav_value = _observed_decimal(observation["nav"], "matrixport account NAV")
        if nav_value is None:
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_NAV_CLOSURE: an account NAV is unavailable"
            )
        nav_days[date.fromisoformat(str(observation["as_of_date"]))] = nav_value
    # Gap detection against the independent published-NAV calendar: every published day
    # between the first and last held day (bounded by the declared boundary, the cutoff and the
    # admitted FX end) must have a holdings row; a missing run of days is refused, not passed.
    if active_days:
        window_end = min(
            _day(
                catalog.get("observed_boundary_date"),
                "matrixport observed_boundary_date",
            ),
            fx_end,
            financial_cutoff if financial_cutoff is not None else fx_end,
        )
        if max(day for (_product, day) in held_days) < window_end:
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_GAP: the holdings end before the declared "
                f"boundary {window_end.isoformat()}"
            )
        missing = sorted(
            {
                day
                for (_product, day) in published_nav
                if min(active_days) <= day <= window_end
            }
            - {day for (_product, day) in held_days}
        )
        if missing:
            raise ProviderLedgerError(
                "MATRIXPORT_POSITIONS_GAP: published unit NAV days with no holdings "
                "row inside the held window: "
                + ", ".join(d.isoformat() for d in missing)
            )
    for label, days in (
        (
            "a NAV day has no position rows",
            sorted(set(nav_days) - set(totals) - native_absent),
        ),
        (
            "a position day has no NAV observation",
            sorted(set(totals) - set(nav_days)),
        ),
    ):
        if days:
            raise ProviderLedgerError(
                f"MATRIXPORT_POSITIONS_NAV_CLOSURE: {label}: "
                + ", ".join(d.isoformat() for d in days)
            )
    for day in sorted(nav_days):
        # The position value and the independent published-NAV value must both close
        # to the account NAV.  A valued day with no published unit NAV was refused above
        # (MATRIXPORT_POSITIONS_NAV_DAILY_ABSENT), so every day here has both.
        for amount in (totals[day], independent[day]):
            if abs(amount - nav_days[day]) > MATRIXPORT_POSITIONS_NAV_TOLERANCE_USD:
                raise ProviderLedgerError(
                    "MATRIXPORT_POSITIONS_NAV_CLOSURE: position rows differ from the "
                    f"account NAV on {day.isoformat()} by more than "
                    f"{MATRIXPORT_POSITIONS_NAV_TOLERANCE_USD} USD"
                )
    return positions


def _matrixport_capital_anchors(
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    fx_rates: tuple[
        str,
        Mapping[tuple[str, date], Decimal],
        tuple[SourceArtifact, SourceArtifact],
    ]
    | None = None,
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Admit exact strategy subscriptions without allocating wallet deposits.

    A wallet deposit proves only account-level funding.  It does not establish
    the strategy's funded amount across currencies, fees, or retained cash.
    The subscription record, by contrast, names the product and its exact
    source-declared subscription amount.

    Given an admitted FX generation, a non-USD anchor also carries
    ``event_time_fx``, the close of its own event date, which a reader applies
    once to the native amount.
    """
    account_id = _CSV_FACT_ACCOUNT[_MATRIXPORT]
    source_run_id = _run_id(catalog.get("source_run_id"), "matrixport.source_run_id")
    run_root = root / "output" / source_run_id
    artifact_id = "csv/subscription_details.csv"
    artifact = _find_manifest_artifact(
        manifest, artifact_id, "matrixport subscription details"
    )
    rows = _verified_csv_rows(
        _exact_file(run_root, Path(artifact_id), "matrixport subscription details"),
        artifact.sha256,
        {
            "actual_subscription_amount",
            "confirm_nav_time_utc",
            "order_id",
            "product_id",
            "subscription_amount",
            "subscription_currency",
            "subscription_time_utc",
        },
        "matrixport subscription details",
    )
    # The tracked product is the account's one subscription: its identity is
    # read from that row, and any second subscription (or a row without an
    # exact product and order) is refused rather than chosen between.
    if len(rows) != 1 or not all(
        str(rows[0].get(field) or "").strip() for field in ("product_id", "order_id")
    ):
        raise ProviderLedgerError("MATRIXPORT_ROBUXIO_SUBSCRIPTION_IDENTITY_DIFFERS")
    nav_artifact_id = "csv/daily_portfolio_totals.csv"
    nav_artifact = _find_manifest_artifact(
        manifest, nav_artifact_id, "matrixport daily portfolio totals"
    )
    nav_rows = _verified_csv_rows(
        _exact_file(
            run_root, Path(nav_artifact_id), "matrixport daily portfolio totals"
        ),
        nav_artifact.sha256,
        {
            "portfolio_value_usd_observed",
            "portfolio_value_usd_strict",
            "strict_complete",
            "utc_date",
        },
        "matrixport daily portfolio totals",
    )
    # Every retained Robuxio holding is USDT labelled
    # ``assumed_stablecoin_parity``, so the provider-reported USD route
    # qualifies no day at all and the one subscription was silently skipped.
    # The NAV series does not depend on that route: it converts each native
    # holding by the owner-selected daily close.  The anchor now rests on the
    # same evidence.
    fx_daily_totals: dict[date, tuple[Decimal, list[dict[str, Any]]]] | None = None
    native_totals: dict[date, dict[str, Decimal]] = {}
    source_backed_dates: set[date] = set()
    if fx_rates is None:
        source_backed_dates = _matrixport_source_backed_usd_dates(manifest, run_root)
    else:
        fx_daily_totals = _matrixport_daily_fx_totals(
            manifest, run_root, fx_rates, financial_cutoff, cutoff_findings
        )
        native_totals = _matrixport_daily_native_totals(
            manifest, run_root, financial_cutoff
        )

    def timestamp_day(value: object, name: str) -> date:
        try:
            return datetime.fromisoformat(
                _text(value, name).replace("Z", "+00:00")
            ).date()
        except ValueError as exc:
            raise ProviderLedgerError(f"{name} is not an ISO timestamp") from exc

    nav_rows_by_day: dict[date, list[dict[str, str]]] = defaultdict(list)
    for row in nav_rows:
        nav_rows_by_day[
            _day(row.get("utc_date"), "matrixport portfolio utc_date")
        ].append(row)

    anchors: list[dict[str, Any]] = []
    for row in sorted(
        rows, key=lambda item: (item["subscription_time_utc"], item["order_id"])
    ):
        amount = _observed_decimal(
            row.get("subscription_amount"), "matrixport subscription amount"
        )
        actual_amount = _observed_decimal(
            row.get("actual_subscription_amount"),
            "matrixport actual subscription amount",
        )
        if (
            amount is None
            or amount <= 0
            or actual_amount is None
            or actual_amount != amount
        ):
            raise ProviderLedgerError(
                "matrixport subscription amount is absent, non-positive, or inconsistent"
            )
        event_day = timestamp_day(
            row["subscription_time_utc"], "matrixport subscription time"
        )
        recognition_day = timestamp_day(
            row["confirm_nav_time_utc"], "matrixport subscription confirmation time"
        )
        if financial_cutoff is not None and (
            event_day > financial_cutoff or recognition_day > financial_cutoff
        ):
            _excluded_source_row(
                cutoff_findings,
                "matrixport",
                "capital_anchors",
                artifact_id,
                row,
                event_day,
                financial_cutoff,
            )
            continue
        if fx_rates is not None and recognition_day > _admitted_fx_end(fx_rates):
            # A subscription the admitted FX cannot value is not a silently
            # skipped anchor: the account's opening has no USD value.
            raise ProviderLedgerError(
                "portfolio FX lacks "
                f"{_text(row.get('subscription_currency'), 'currency')}/USD on "
                f"{recognition_day.isoformat()}"
            )
        qualified = (
            recognition_day in source_backed_dates
            if fx_daily_totals is None
            else recognition_day in fx_daily_totals
        )
        if not qualified:
            continue
        if recognition_day < event_day:
            raise ProviderLedgerError(
                "matrixport subscription recognition predates subscription"
            )
        # The subscription's economic date remains evidence of when capital
        # was committed.  Its funded epoch starts only when that capital is
        # recognized in the account NAV.
        strategy_id, mapping_status = _mapped_strategy_for_account(
            account_id, recognition_day, accounts, strategies, assignments
        )
        source_record_id = _text(
            row.get("order_id"), "matrixport subscription order_id"
        )
        opening = not anchors
        subscription_currency = _text(
            row.get("subscription_currency"),
            "matrixport subscription currency",
        )
        anchor: dict[str, Any] = {
            "account_id": account_id,
            "amount": {
                "currency": subscription_currency,
                "status": "AVAILABLE",
                "value": format(amount.normalize(), "f"),
            },
            "capital_type": (
                "OPENING_CAPITAL_ANCHOR" if opening else "STRATEGY_CAPITAL_ALLOCATION"
            ),
            "event_date": event_day.isoformat(),
            "evidence_layer": "ACCOUNT_LIVE",
            "generation_id": generation_id,
            "mapping_basis": "EXACT_STRATEGY_SUBSCRIPTION",
            "mapping_status": mapping_status,
            "nav_recognition_date": recognition_day.isoformat(),
            "provider_id": "matrixport",
            "record_id": f"matrixport-capital-anchor:{source_record_id}",
            "source_artifact_id": artifact_id,
            "source_product_id": _text(
                row.get("product_id"), "matrixport subscription product_id"
            ),
            "source_record_id": source_record_id,
            "strategy_id": strategy_id,
        }
        if opening and fx_daily_totals is not None:
            recognition_holdings = native_totals.get(recognition_day, {})
            if set(recognition_holdings) != {subscription_currency}:
                raise ProviderLedgerError(
                    "MATRIXPORT_OPENING_NAV_UNAVAILABLE: the recognition day's "
                    "active holdings are not the subscription currency alone"
                )
            if recognition_holdings[subscription_currency].quantize(
                Decimal("0.01")
            ) != amount.quantize(Decimal("0.01")):
                raise ProviderLedgerError(
                    "MATRIXPORT_OPENING_NAV_SUBSCRIPTION_MISMATCH"
                )
            opening_value, valuation_fx = fx_daily_totals[recognition_day]
            if opening_value <= 0:
                raise ProviderLedgerError(
                    "MATRIXPORT_OPENING_NAV_UNAVAILABLE: the owner-selected "
                    "conversion is non-positive"
                )
            anchor["opening_nav"] = {
                "currency": "USD",
                "status": "AVAILABLE",
                "value": format(opening_value.normalize(), "f"),
            }
            anchor["nav_source_artifact_id"] = "csv/daily_holdings.csv"
            anchor["valuation_fx"] = valuation_fx
        elif opening:
            matched_nav_rows = nav_rows_by_day.get(recognition_day, [])
            if len(matched_nav_rows) != 1:
                raise ProviderLedgerError(
                    "MATRIXPORT_OPENING_NAV_UNAVAILABLE: expected one daily "
                    "account total at subscription recognition"
                )
            matched_nav = matched_nav_rows[0]
            observed_nav = _observed_decimal(
                matched_nav.get("portfolio_value_usd_observed"),
                "matrixport opening portfolio_value_usd_observed",
            )
            strict_nav = _observed_decimal(
                matched_nav.get("portfolio_value_usd_strict"),
                "matrixport opening portfolio_value_usd_strict",
            )
            if (
                matched_nav.get("strict_complete") != "true"
                or observed_nav is None
                or strict_nav is None
                or observed_nav <= 0
                or observed_nav != strict_nav
            ):
                raise ProviderLedgerError(
                    "MATRIXPORT_OPENING_NAV_UNAVAILABLE: first account total "
                    "is partial, absent, non-positive, or inconsistent"
                )
            if observed_nav.quantize(Decimal("0.01")) != amount.quantize(
                Decimal("0.01")
            ):
                raise ProviderLedgerError(
                    "MATRIXPORT_OPENING_NAV_SUBSCRIPTION_MISMATCH"
                )
            anchor["opening_nav"] = {
                "currency": "USD",
                "status": "AVAILABLE",
                "value": format(observed_nav.normalize(), "f"),
            }
            anchor["nav_source_artifact_id"] = nav_artifact_id
        if fx_rates is not None and subscription_currency != "USD":
            # The contributed amount converts once, at the close of the day the
            # subscription was made: the contract's INVESTED_CAPITAL rule
            # ACCEPTED_EVENT_TIME_FX_FOR_NON_USD_FLOWS, under which a missing
            # rate fails closed (MISSING_FX_IS_INCOMPLETE).  This is the last
            # step so every earlier check keeps its precedence.  The anchor
            # keeps its native amount; ``valuation_fx`` and ``opening_nav`` keep
            # the recognition-day close that values the opening NAV, and a USD
            # anchor needs no conversion.
            anchor["event_time_fx"] = _daily_fx_evidence(
                subscription_currency, event_day, fx_rates
            )
        anchors.append(anchor)
    return anchors


# real fills run 13:00-22:59 UTC (the fund trades a few minutes before the US close)
_QUANTBASE_LATEST_FILL_UTC_HOUR: Final = 23


def _quantbase_restated_days(
    manifest: GenerationManifest,
    root: Path,
    run_id: str,
    price_rows: Sequence[Mapping[str, Any]],
    fill_closes: Mapping[str, Mapping[date, Decimal]],
) -> dict[date, quantbase_fund_days.FundDay]:
    """Fund-day values with each day's fills included (#909)."""

    activity_rel = Path("csv/account_activity.csv")
    artifact = _find_manifest_artifact(
        manifest, f"source/{activity_rel.as_posix()}", "quantbase account activity"
    )
    rows = _verified_csv_rows(
        _exact_file(
            root / "source-runs" / run_id / "artifacts",
            activity_rel,
            "quantbase account activity",
        ),
        artifact.sha256,
        {"activity_type", "filled_at", "fund", "fund_title", "quantity", "symbol"},
        "quantbase account activity",
    )
    fund_id = _quantbase_fund_id(rows)
    legs: list[quantbase_fund_days.Leg] = []
    for row in rows:
        filled_at = str(row.get("filled_at") or "").strip()
        if row.get("activity_type") != "order" or row.get("fund") != fund_id:
            continue
        if not filled_at:
            continue
        quantity = _observed_decimal(row.get("quantity"), "quantbase order quantity")
        if quantity is None:
            continue
        stamp = _utc_timestamp(filled_at, "quantbase order filled_at")
        if int(stamp[11:13]) >= _QUANTBASE_LATEST_FILL_UTC_HOUR:
            # the fill day is the UTC calendar day while the dashboard is dated by the US calendar
            # day: a fill this late could belong to the next dashboard day
            raise ProviderLedgerError(
                f"quantbase order filled_at {filled_at} is at or after "
                f"{_QUANTBASE_LATEST_FILL_UTC_HOUR}:00 UTC: its calendar day is ambiguous against "
                "the dashboard day"
            )
        legs.append(
            (date.fromisoformat(stamp[:10]), str(row.get("symbol") or ""), quantity)
        )
    dashboard: dict[date, Decimal] = {}
    for price_row in price_rows:
        value = _observed_decimal(price_row.get("value"), "quantbase Volatis value")
        if value is not None and value > 0:
            dashboard[_quantbase_day(price_row["time"], "quantbase Volatis time")] = (
                value
            )
    corrected = quantbase_fund_days.corrected_values(dashboard, legs, fill_closes)
    if not quantbase_fund_days.closes_reproduce_the_dashboard(corrected, legs):
        valued, failed = quantbase_fund_days.non_fill_closure_failures(corrected, legs)
        if valued < quantbase_fund_days.MIN_NON_FILL_DAYS:
            raise ProviderLedgerError(
                "quantbase_fill_closes cannot be trusted: only "
                f"{valued} non-fill days are valued (at least "
                f"{quantbase_fund_days.MIN_NON_FILL_DAYS} are needed to show that the closes "
                "reproduce the dashboard)"
            )
        raise ProviderLedgerError(
            "quantbase_fill_closes do not reproduce the dashboard on non-fill days "
            f"({failed} of {valued} valued days fail the holdings x close rebuild): the "
            "close series is in other units than the order quantities (split-adjusted?)"
        )
    return corrected


def _quantbase_nav_observations(
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
    fill_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
) -> list[dict[str, Any]]:
    """Admit Quantbase Volatis daily dashboard values as strategy NAV observations.

    The dashboard value of a day with fills is its pre-fill holdings at that day's
    close (#909).  With governed ``fill_closes`` the day is restated to its post-fill
    holdings (see ``quantbase_fund_days``); without them the dashboard value is kept.
    """
    account_id = _CSV_FACT_ACCOUNT[_QUANTBASE]
    run_id = _run_id(
        _object(catalog.get("legacy_lineage"), "quantbase.legacy_lineage").get(
            "run_id"
        ),
        "quantbase.legacy_lineage.run_id",
    )
    relative_path = _QUANTBASE_PRICEHISTORY
    artifact_id = f"source/{relative_path}"
    artifact = _find_manifest_artifact(
        manifest, artifact_id, "quantbase Volatis pricehistory"
    )
    path = _exact_file(
        root / "source-runs" / run_id / "artifacts",
        Path(relative_path),
        "quantbase Volatis pricehistory",
    )
    rows = _verified_csv_rows(
        path, artifact.sha256, {"time", "value"}, "quantbase Volatis pricehistory"
    )
    restated: dict[date, quantbase_fund_days.FundDay] = {}
    if fill_closes is not None:
        restated = _quantbase_restated_days(manifest, root, run_id, rows, fill_closes)
    observations: list[dict[str, Any]] = []
    for row in rows:
        value = _observed_decimal(row.get("value"), "quantbase Volatis value")
        if value is None or value <= 0:
            continue
        day = _quantbase_day(row["time"], "quantbase Volatis time")
        if financial_cutoff is not None and day > financial_cutoff:
            _excluded_source_row(
                cutoff_findings,
                "quantbase",
                "nav_observations",
                artifact_id,
                row,
                day,
                financial_cutoff,
            )
            continue
        strategy_id, mapping_status = _mapped_strategy_for_account(
            account_id, day, accounts, strategies, assignments
        )
        source_id = day.isoformat()
        # Same wrapped {currency, status, value} money shape as the catalog
        # providers — downstream readers require it.
        wrapped = {"currency": "USD", "status": "AVAILABLE", "value": row["value"]}
        fund_day = restated.get(day)
        if fund_day is not None and fund_day.status == quantbase_fund_days.RESTATED:
            wrapped = {
                "currency": "USD",
                "status": "AVAILABLE",
                "value": format(fund_day.value.quantize(Decimal("0.01")), "f"),
            }
        observations.append(
            {
                "account_id": account_id,
                "as_of_date": source_id,
                **(
                    {
                        "fill_restatement": {
                            "dashboard_value": row["value"],
                            "status": fund_day.status,
                        }
                    }
                    if fund_day is not None
                    else {}
                ),
                "evidence_layer": "ACCOUNT_LIVE",
                "generation_id": generation_id,
                "mapping_status": mapping_status,
                "market_value": dict(wrapped),
                "nav": dict(wrapped),
                "provider_id": "quantbase",
                "record_id": f"quantbase:{source_id}",
                "source_artifact_id": artifact_id,
                "source_record_id": source_id,
                "strategy_id": strategy_id,
                # This is fund NAV, not the linked brokerage account total.
                # Brokerage transfers therefore remain ACCOUNT_ONLY evidence
                # until an independently matching brokerage valuation exists.
                "value_basis": "STRATEGY_NAV",
            }
        )
    return observations


#: The snapshot's lines must sum to the strategy NAV of its day to the cent.
_QUANTBASE_SNAPSHOT_CENT: Final = Decimal("0.01")
#: A holding valued at an earlier cutoff from the NAV must imply a price within this
#: relative distance of the snapshot price (an independent test of the share count).
_QUANTBASE_IMPLIED_PRICE_TOLERANCE: Final = Decimal("0.01")
_QUANTBASE_HOLDINGS: Final = "csv/dashboard_Volatis_Strategy_holdings.csv"
_QUANTBASE_REBALANCES: Final = "csv/volatis_strategy_rebalance_history.csv"
_QUANTBASE_ACTIVITY_DATES: Final = (
    "filled_at",
    "completed_at",
    "date",
    "time",
    "created_at",
)


def _quantbase_snapshot_day(catalog: Mapping[str, Any]) -> date:
    """The New York day the holdings snapshot was captured, from the capture itself.

    Not the generation's as-of date: a generation can carry an earlier as-of than the
    moment its holdings file was captured.
    """

    for dataset in _objects(catalog.get("datasets", []), "quantbase.datasets"):
        if dataset.get("relative_path") != _QUANTBASE_HOLDINGS:
            continue
        if dataset.get("snapshot_kind") != "CAPTURE_TIME_SNAPSHOT":
            raise ProviderLedgerError(
                "quantbase holdings are not a capture-time snapshot"
            )
        captured = datetime.fromisoformat(
            _utc_timestamp(
                dataset.get("captured_at"), "quantbase holdings captured_at"
            ).replace("Z", "+00:00")
        )
        return captured.astimezone(ZoneInfo("America/New_York")).date()
    raise ProviderLedgerError(
        "quantbase holdings capture time is absent from the catalog"
    )


_QUANTBASE_CASH_SYMBOL: Final = "$USD"
# the vendor's NAV of a day values the holdings it opened the day with at that day's official
# close; the replayed opening holdings must reproduce it within a hundredth of a percent
_QUANTBASE_OPENING_TOLERANCE: Final = Decimal("0.0001")
_QUANTBASE_ROLLBACK_SCALE_TOLERANCE: Final = Decimal("0.001")
# A next-day capture whose cutoff day carries the rebalance: the vendor NAV of that day
# values the opening holdings at the close, the cutoff holdings are the post-rebalance
# ones, so the two differ by the move between the fills and the close.
_QUANTBASE_NEXT_DAY_REBALANCE_SCALE_TOLERANCE: Final = Decimal("0.01")
# holdings snapshots print shares to two places, replayed orders carry nine
_QUANTBASE_REPLAY_QUANTITY_TOLERANCE: Final = Decimal("0.005")


def quantbase_activity_day(row: Mapping[str, Any]) -> date | None:
    """An activity's effective day (New York): the latest of the dates it carries."""

    days = [
        datetime.fromisoformat(
            _utc_timestamp(
                str(row[column]).strip(), f"quantbase activity {column}"
            ).replace("Z", "+00:00")
        )
        .astimezone(ZoneInfo("America/New_York"))
        .date()
        for column in _QUANTBASE_ACTIVITY_DATES
        if str(row.get(column) or "").strip()
    ]
    return max(days, default=None)


def _quantbase_rollback_decimal(value: object) -> Decimal:
    """A quantity or proportion cell: blank is zero, anything else a finite decimal."""

    text = str(value if value is not None else "").strip()
    if not text:
        return Decimal(0)
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise ProviderLedgerError("quantbase roll-back amount is not a number") from exc
    if not parsed.is_finite():
        raise ProviderLedgerError("quantbase roll-back amount is not finite")
    return parsed


def _quantbase_rollback(value: object) -> dict[str, Any]:
    """The declared roll-back set (spec key ``quantbase_rollback``): the cutoff, the
    snapshot day, the strategy fund's title and EXACTLY the rebalance rows and account
    activity rows the snapshot holds after the cutoff."""

    top = _object(value, "quantbase_rollback")
    if set(top) != {"cutoff", "snapshot_day", "fund_title", "rebalances", "activity"}:
        raise ProviderLedgerError("quantbase_rollback keys differ")
    rebalances: list[tuple[date, str, Decimal]] = []
    for item in _objects(top["rebalances"], "quantbase_rollback.rebalances"):
        if set(item) != {"date", "symbol", "proportion"}:
            raise ProviderLedgerError("quantbase_rollback rebalance keys differ")
        rebalances.append(
            (
                _day(item["date"], "quantbase_rollback rebalance date"),
                _text(item["symbol"], "quantbase_rollback rebalance symbol"),
                _quantbase_rollback_decimal(item["proportion"]),
            )
        )
    activity: list[tuple[str, str, str, Decimal]] = []
    for item in _objects(top["activity"], "quantbase_rollback.activity"):
        if set(item) != {"id", "activity_type", "symbol", "quantity"}:
            raise ProviderLedgerError("quantbase_rollback activity keys differ")
        activity.append(
            (
                _text(item["id"], "quantbase_rollback activity id"),
                _text(item["activity_type"], "quantbase_rollback activity type"),
                str(item["symbol"]).strip(),
                _quantbase_rollback_decimal(item["quantity"]),
            )
        )
    # An empty declared set is the next-day capture: the multiset equality in
    # _quantbase_check_rollback_set then proves nothing was booked after the cutoff.
    return {
        "cutoff": _day(top["cutoff"], "quantbase_rollback.cutoff"),
        "snapshot_day": _day(top["snapshot_day"], "quantbase_rollback.snapshot_day"),
        "fund_title": _text(top["fund_title"], "quantbase_rollback.fund_title"),
        "rebalances": sorted(rebalances),
        "activity": sorted(activity),
    }


def _quantbase_check_rollback_set(
    rollback: Mapping[str, Any],
    cutoff_day: date,
    snapshot_day: date,
    later_rebalances: list[tuple[date, str, Decimal]],
    later_activity: list[tuple[str, str, str, Decimal]],
) -> None:
    """The rows after the cutoff must be exactly the declared set: no extra row, no
    missing row, no changed amount (multiset equality)."""

    if rollback["cutoff"] != cutoff_day or rollback["snapshot_day"] != snapshot_day:
        raise ProviderLedgerError(
            "quantbase roll-back is declared for another cutoff or snapshot day"
        )
    if sorted(later_rebalances) != rollback["rebalances"]:
        raise ProviderLedgerError(
            "quantbase rebalance rows after the cutoff differ from the declared "
            "roll-back set"
        )
    if sorted(later_activity) != rollback["activity"]:
        raise ProviderLedgerError(
            "quantbase account activity after the cutoff differs from the declared "
            "roll-back set"
        )


def _quantbase_rounding_slack(quantity: Decimal, price: Decimal) -> Decimal:
    """How far quantity x price can sit from the value because the vendor prints both to
    two decimals: each is off by up to 0.005 of its last place, and no more (a share count
    that is wrong stays far outside it)."""

    half = Decimal("0.005")
    cents = Decimal("0.01")
    slack = Decimal(0)
    if price == price.quantize(cents):
        slack += abs(quantity) * half
    if quantity == quantity.quantize(cents):
        slack += abs(price) * half
    return slack


def _quantbase_roll_back(
    rollback: Mapping[str, Any],
    *,
    orders: Sequence[tuple[str, date, str, Decimal]],
    fund_ids: set[str],
    snapshot_holdings: Sequence[tuple[str, Decimal]],
    snapshot_cash: Decimal,
    cutoff_day: date,
    cutoff_nav: Decimal | None,
    closes: Mapping[str, Mapping[date, Decimal]],
    relaxed_scale_tolerance: Decimal | None = None,
) -> tuple[
    Decimal,
    list[tuple[str, Decimal, Decimal, Decimal]],
    dict[str, Decimal],
    dict[str, Any],
]:
    """The holdings at the cutoff by replaying the strategy fund's filled orders.

    Returns the cash, the risky holdings as (symbol, shares, value, official close of the
    cutoff), their values and the evidence.  Refuses unless the replay of ALL orders
    reproduces the snapshot, the holdings before the cutoff day close to the vendor NAV at
    the official closes, and every held symbol has an official close of the cutoff."""

    del rollback  # the declared set was already matched against the rows
    if len(fund_ids) != 1 or "" in fund_ids:
        raise ProviderLedgerError(
            "quantbase roll-back needs exactly one fund id for the strategy title"
        )
    (fund_id,) = fund_ids
    mine = [(day, sym, qty) for fund, day, sym, qty in orders if fund == fund_id]
    everything: dict[str, Decimal] = defaultdict(Decimal)
    opening: dict[str, Decimal] = defaultdict(Decimal)
    at_cutoff: dict[str, Decimal] = defaultdict(Decimal)
    for day, sym, qty in mine:
        everything[sym] += qty
        if day < cutoff_day:
            opening[sym] += qty
        if day <= cutoff_day:
            at_cutoff[sym] += qty
    snapshot = dict(snapshot_holdings)
    snapshot[_QUANTBASE_CASH_SYMBOL] = (
        snapshot.get(_QUANTBASE_CASH_SYMBOL, Decimal(0)) + snapshot_cash
    )
    for sym in set(everything) | set(snapshot):
        if (
            abs(everything.get(sym, Decimal(0)) - snapshot.get(sym, Decimal(0)))
            > _QUANTBASE_REPLAY_QUANTITY_TOLERANCE
        ):
            raise ProviderLedgerError(
                f"quantbase order replay does not reproduce the snapshot for {sym}"
            )
    if cutoff_nav is None or cutoff_nav <= 0:
        raise ProviderLedgerError("quantbase holdings cannot be valued at the cutoff")
    opening_value = opening.get(_QUANTBASE_CASH_SYMBOL, Decimal(0))
    for sym, qty in opening.items():
        if sym == _QUANTBASE_CASH_SYMBOL or qty == 0:
            continue
        close = closes.get(sym, {}).get(cutoff_day)
        if close is None:
            raise ProviderLedgerError(
                f"quantbase roll-back needs the official close of {sym} on the cutoff"
            )
        opening_value += qty * close
    opening_residual = opening_value - cutoff_nav
    if abs(opening_residual) > _QUANTBASE_OPENING_TOLERANCE * cutoff_nav:
        raise ProviderLedgerError(
            "quantbase holdings before the cutoff day do not close to the strategy NAV "
            "of the cutoff at the official closes"
        )
    cash = at_cutoff.get(_QUANTBASE_CASH_SYMBOL, Decimal(0))
    held = sorted(
        (sym, qty)
        for sym, qty in at_cutoff.items()
        if sym != _QUANTBASE_CASH_SYMBOL and qty != 0
    )
    if not held or cash < 0 or cutoff_nav <= cash:
        raise ProviderLedgerError("quantbase holdings cannot be valued at the cutoff")
    raw: dict[str, Decimal] = {}
    for sym, qty in held:
        close = closes.get(sym, {}).get(cutoff_day)
        if close is None or qty < 0:
            raise ProviderLedgerError(
                "quantbase roll-back needs a long holding and the official close of "
                f"{sym} on the cutoff"
            )
        raw[sym] = qty * close
    total = cutoff_nav - cash
    scale = total / sum(raw.values(), Decimal(0))
    # The relaxed bound exists only for a cutoff-day rebalance: with no order filled on
    # the cutoff day the cutoff holdings are the opening ones and the opening check
    # above already pins their value to the NAV, so the strict bound stays.
    cutoff_day_orders = any(
        day == cutoff_day and sym != _QUANTBASE_CASH_SYMBOL and qty != 0
        for day, sym, qty in mine
    )
    scale_tolerance = (
        relaxed_scale_tolerance
        if relaxed_scale_tolerance is not None and cutoff_day_orders
        else _QUANTBASE_ROLLBACK_SCALE_TOLERANCE
    )
    if abs(scale - 1) > scale_tolerance:
        raise ProviderLedgerError(
            "quantbase rolled-back holdings at the official closes differ from the "
            "strategy NAV by more than the tolerance"
        )
    values: dict[str, Decimal] = {}
    for sym, _qty in held[:-1]:
        values[sym] = (raw[sym] * scale).quantize(Decimal("0.000001"))
    values[held[-1][0]] = total - sum(values.values(), Decimal(0))
    risky = [(sym, qty, values[sym], closes[sym][cutoff_day]) for sym, qty in held]
    evidence = {
        "fund_id": fund_id,
        "replay_order_rows": len(mine),
        "replay_reproduces_snapshot": True,
        "opening_value_at_official_closes_usd": format(opening_value, "f"),
        "opening_residual_to_nav_usd": format(opening_residual, "f"),
        "official_close_value_usd": format(sum(raw.values(), Decimal(0)), "f"),
        "value_scale_to_nav": format(scale, "f"),
        "opening_tolerance": str(_QUANTBASE_OPENING_TOLERANCE),
        "scale_tolerance": str(scale_tolerance),
        # recorded only for the next-day shape: the same-day evidence bytes are unchanged
        **(
            {
                "cutoff_day_orders": cutoff_day_orders,
                "disclosure": (
                    "post-rebalance position valued at vendor NAV; official-close "
                    f"valuation differs by {abs(scale - 1) * 100:.3f}%"
                    if cutoff_day_orders
                    else "cutoff holdings equal the opening holdings, valued at vendor NAV"
                ),
            }
            if relaxed_scale_tolerance is not None
            else {}
        ),
    }
    return cash, risky, values, evidence


def _quantbase_positions(
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    financial_cutoff: date | None = None,
    fill_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
    rollback: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The Volatis strategy's holdings at the cutoff, from the capture-time snapshot.

    Quantbase publishes holdings only as the snapshot taken when the run was captured
    (the New York day of the holdings dataset's ``captured_at``), not as a daily series.
    The snapshot stands for the cutoff holdings only when nothing happened in the
    account between the cutoff and the capture: any rebalance row, and any account
    activity of any type (a fill, a dividend, a journal, a fee), dated after the cutoff
    and not after the snapshot day refuses the build.  The snapshot's lines must sum to
    the strategy NAV of its day to the cent.  When the cutoff precedes the snapshot the
    single risky holding is valued as the strategy NAV of the cutoff less the exact cash
    line, labelled derived, and that value must imply a price within one percent of the
    snapshot price (so a wrong share count cannot pass); more than one risky holding
    cannot be valued that way and refuses.

    The share count is tested against an INDEPENDENT price when the governed closes
    (``fill_closes``) hold the symbol's official close of the day the position is valued:
    shares times that close must match the value within 0.1 percent, else the build
    refuses.  Without such a close the row says ``independent_price_check`` is
    ``UNAVAILABLE``, so a closure that declares completeness can require ``PASSED``.

    With a declared ``rollback`` (spec key ``quantbase_rollback``) the snapshot may postdate
    the cutoff by exactly the declared rows: the rebalance rows and account-activity rows
    dated after the cutoff must EQUAL the declared set (multiset equality: no extra, no
    missing, no changed amount), else the build refuses as above.  The holdings at the
    cutoff are then the replay of the strategy fund's filled orders up to the cutoff; the
    replay of ALL orders must reproduce the snapshot quantities (so it is complete), the
    holdings before the cutoff day valued at the official closes of the cutoff must close
    to the vendor NAV of the cutoff (the vendor's own start-of-day convention), and every
    held symbol needs an official close of the cutoff (the independent check is required).
    Any number of risky holdings is allowed; their values are the official-close values
    scaled pro rata to the vendor NAV less the cash.
    """

    if not any(
        item.artifact_id == f"source/{_QUANTBASE_HOLDINGS}"
        for item in manifest.artifacts
    ):
        # An earlier capture carries no holdings file: no positions fact, not an error.
        return []
    snapshot_day = _quantbase_snapshot_day(catalog)
    account_id = _CSV_FACT_ACCOUNT[_QUANTBASE]
    run_id = _run_id(
        _object(catalog.get("legacy_lineage"), "quantbase.legacy_lineage").get(
            "run_id"
        ),
        "quantbase.legacy_lineage.run_id",
    )
    artifacts_root = root / "source-runs" / run_id / "artifacts"

    def read(relative: str, columns: set[str], name: str) -> list[dict[str, Any]]:
        artifact = _find_manifest_artifact(manifest, f"source/{relative}", name)
        return _verified_csv_rows(
            _exact_file(artifacts_root, Path(relative), name),
            artifact.sha256,
            columns,
            name,
        )

    cutoff_day = (
        snapshot_day
        if financial_cutoff is None
        else min(financial_cutoff, snapshot_day)
    )
    holdings = read(
        _QUANTBASE_HOLDINGS,
        {"symbol", "quantity", "value", "latest_price", "percentage"},
        "quantbase Volatis holdings",
    )
    rebalances = read(
        _QUANTBASE_REBALANCES,
        {"date", "symbol", "proportion"},
        "quantbase Volatis rebalance history",
    )
    activity = read(
        "csv/account_activity.csv",
        {"activity_type", "amount", "created_at", "fund", "id", "time", "type"},
        "quantbase account activity",
    )
    navs = {
        _quantbase_day(row["time"], "quantbase Volatis time"): _observed_decimal(
            row.get("value"), "quantbase Volatis value"
        )
        for row in read(
            _QUANTBASE_PRICEHISTORY,
            {"time", "value"},
            "quantbase Volatis pricehistory",
        )
    }
    last_rebalance: date | None = None
    later_rebalances: list[tuple[date, str, Decimal]] = []
    for row in rebalances:
        day = _day(row["date"], "quantbase rebalance date")
        if cutoff_day < day <= snapshot_day:
            if rollback is None:
                raise ProviderLedgerError(
                    "quantbase holdings snapshot postdates a rebalance after the cutoff"
                )
            later_rebalances.append(
                (
                    day,
                    str(row["symbol"]).strip(),
                    _quantbase_rollback_decimal(row["proportion"]),
                )
            )
        if day <= cutoff_day and (last_rebalance is None or day > last_rebalance):
            last_rebalance = day
    last_activity: date | None = None
    later_activity: list[tuple[str, str, str, Decimal]] = []
    orders: list[tuple[str, date, str, Decimal]] = []
    fund_ids: set[str] = set()
    for row in activity:
        # An activity's effective day is the latest of the dates it carries: an order is
        # filled_at, a dividend date, a journal completed_at, anything else created_at.
        activity_day = quantbase_activity_day(row)
        if activity_day is None:
            raise ProviderLedgerError("quantbase account activity row has no date")
        if rollback is not None:
            title = str(row.get("fund_title") or "").strip()
            if title == rollback["fund_title"]:
                fund_ids.add(str(row.get("fund") or "").strip())
        if cutoff_day < activity_day <= snapshot_day:
            if rollback is None:
                raise ProviderLedgerError(
                    "quantbase account has activity after the cutoff "
                    f"({row.get('activity_type')}): the snapshot is not the cutoff "
                    "holdings"
                )
            later_activity.append(
                (
                    str(row.get("id") or "").strip(),
                    str(row.get("activity_type") or "").strip(),
                    str(row.get("symbol") or "").strip(),
                    _quantbase_rollback_decimal(row.get("quantity")),
                )
            )
        if (
            rollback is not None
            and str(row.get("activity_type") or "").strip() == "order"
            and str(row.get("executed") or "").strip() == "Y"
        ):
            orders.append(
                (
                    str(row.get("fund") or "").strip(),
                    activity_day,
                    str(row.get("symbol") or "").strip(),
                    _quantbase_rollback_decimal(row.get("quantity")),
                )
            )
        if activity_day <= cutoff_day and (
            last_activity is None or activity_day > last_activity
        ):
            last_activity = activity_day
    if rollback is not None:
        _quantbase_check_rollback_set(
            rollback, cutoff_day, snapshot_day, later_rebalances, later_activity
        )
    cash = Decimal(0)
    risky: list[tuple[str, Decimal, Decimal, Decimal]] = []
    for row in holdings:
        symbol = _text(row.get("symbol"), "quantbase holding symbol")
        value = _observed_decimal(row.get("value"), "quantbase holding value")
        quantity = _observed_decimal(row.get("quantity"), "quantbase holding quantity")
        price = _observed_decimal(row.get("latest_price"), "quantbase holding price")
        if value is None or quantity is None or price is None:
            raise ProviderLedgerError("quantbase holding amount is unavailable")
        if symbol == "$USD":
            cash += value
        else:
            risky.append((symbol, quantity, value, price))
    snapshot_nav = navs.get(snapshot_day)
    # A next-day capture: taken after the cutoff, no daily label after the cutoff, and
    # the declared roll-back set empty (matched above against the rows, so nothing was
    # booked after the cutoff).  Its snapshot day has no vendor NAV by construction, so
    # the snapshot cannot close to one; the NAV proof is the one at the last labelled
    # day, the cutoff, made by the order replay below.  Every other shape is unchanged.
    next_day = (
        rollback is not None
        and snapshot_day > cutoff_day
        and snapshot_nav is None
        and not any(day > cutoff_day for day in navs)
        and not later_rebalances
        and not later_activity
    )
    snapshot_total = cash + sum((v for _s, _q, v, _p in risky), Decimal(0))
    if next_day:
        pass
    elif snapshot_nav is None or snapshot_nav <= 0:
        raise ProviderLedgerError(
            "quantbase strategy NAV is absent on the snapshot day"
        )
    elif abs(snapshot_total - snapshot_nav) > _QUANTBASE_SNAPSHOT_CENT:
        raise ProviderLedgerError(
            "quantbase holdings do not close against the strategy NAV"
        )
    for symbol, quantity, value, price in risky:
        slack = _quantbase_rounding_slack(quantity, price)
        if abs(quantity * price - value) > _QUANTBASE_SNAPSHOT_CENT * 2 + slack:
            raise ProviderLedgerError(
                f"quantbase holding {symbol} quantity times price differs from its value"
            )
    derived = cutoff_day != snapshot_day
    cutoff_nav = navs.get(cutoff_day)
    rolled_evidence: dict[str, Any] | None = None
    if derived and rollback is not None:
        # The snapshot is rolled back to the cutoff by replaying the fund's orders.
        cash, risky, values, rolled_evidence = _quantbase_roll_back(
            rollback,
            orders=orders,
            fund_ids=fund_ids,
            snapshot_holdings=[(sym, q) for sym, q, _v, _p in risky],
            snapshot_cash=cash,
            cutoff_day=cutoff_day,
            cutoff_nav=cutoff_nav,
            closes=fill_closes or {},
            relaxed_scale_tolerance=(
                _QUANTBASE_NEXT_DAY_REBALANCE_SCALE_TOLERANCE if next_day else None
            ),
        )
        rolled_evidence["rollback_rebalance_count"] = len(later_rebalances)
        rolled_evidence["rollback_activity_count"] = len(later_activity)
    elif derived:
        if len(risky) != 1 or cutoff_nav is None or cutoff_nav <= cash:
            raise ProviderLedgerError(
                "quantbase holdings cannot be valued at the cutoff"
            )
        symbol, quantity, _value, snapshot_price = risky[0]
        derived_value = cutoff_nav - cash
        implied = derived_value / quantity
        if (
            abs(implied - snapshot_price)
            > _QUANTBASE_IMPLIED_PRICE_TOLERANCE * snapshot_price
        ):
            raise ProviderLedgerError(
                "quantbase cutoff value implies a price far from the snapshot price: "
                "the share count or the cutoff NAV is wrong"
            )
        values = {symbol: derived_value}
    else:
        values = {symbol: value for symbol, _q, value, _p in risky}
    independent: dict[str, dict[str, str]] = {}
    # the next-day shape scales the cutoff holdings to the start-of-day NAV, so the
    # official-close value may differ from it by up to the same bound
    independent_tolerance = (
        Decimal(rolled_evidence["scale_tolerance"])
        if next_day and rolled_evidence is not None
        else Decimal("0.001")
    )
    for symbol, quantity, _value, _price in risky:
        close = (fill_closes or {}).get(symbol, {}).get(cutoff_day)
        if close is None:
            independent[symbol] = {"status": "UNAVAILABLE"}
            continue
        if (
            abs(quantity * close - values[symbol])
            > independent_tolerance * values[symbol]
        ):
            raise ProviderLedgerError(
                f"quantbase holding {symbol} differs from its shares times the "
                "official close of the cutoff"
            )
        independent[symbol] = {
            "status": "PASSED",
            "close": format(close, "f"),
            "close_date": cutoff_day.isoformat(),
        }
    strategy_id, mapping_status = _mapped_strategy_for_account(
        account_id, cutoff_day, accounts, strategies, assignments
    )
    artifact_id = f"source/{_QUANTBASE_HOLDINGS}"
    # The proofs: the snapshot lines sum to the snapshot NAV to the cent, quantity times
    # price equals each value, nothing happened after the cutoff, and (when derived) the
    # value implies a price near the snapshot price.
    closure = {
        "cash_usd": format(cash, "f"),
        "usd_cash": format(cash, "f"),
        "nav_usd": format(cutoff_nav if derived else snapshot_nav, "f"),
        "nav_date": cutoff_day.isoformat(),
        "snapshot_day": snapshot_day.isoformat(),
        "snapshot_nav_usd": (
            None if snapshot_nav is None else format(snapshot_nav, "f")
        ),
        "snapshot_total_usd": format(snapshot_total, "f"),
        "snapshot_difference_usd": (
            None if snapshot_nav is None else format(snapshot_total - snapshot_nav, "f")
        ),
        **(
            {"snapshot_close_basis": "NEXT_DAY_CAPTURE_NAV_AT_LAST_LABELLED_DAY"}
            if next_day
            else {}
        ),
        "last_rebalance_date": (
            last_rebalance.isoformat() if last_rebalance is not None else None
        ),
        "last_activity_date": (
            last_activity.isoformat() if last_activity is not None else None
        ),
        "activity_after_cutoff_count": 0,
        "cent_tolerance": str(_QUANTBASE_SNAPSHOT_CENT),
        "implied_price_tolerance": str(_QUANTBASE_IMPLIED_PRICE_TOLERANCE),
        **({"rollback": rolled_evidence} if rolled_evidence is not None else {}),
    }
    rows: list[dict[str, Any]] = []
    for symbol, quantity, _value, price in risky:
        source_id = f"{cutoff_day.isoformat()}:{symbol}"
        rows.append(
            {
                "account_id": account_id,
                "as_of_date": cutoff_day.isoformat(),
                "as_of_basis": (
                    "CAPTURE_TIME_SNAPSHOT_ROLLED_BACK_TO_CUTOFF"
                    if rolled_evidence is not None
                    else "CAPTURE_TIME_SNAPSHOT_NO_ACTIVITY_SINCE_CUTOFF"
                ),
                "capture_date": snapshot_day.isoformat(),
                "closure": {
                    **closure,
                    "independent_price_check": independent[symbol]["status"],
                    **(
                        {
                            "independent_close": independent[symbol]["close"],
                            "independent_close_date": independent[symbol]["close_date"],
                        }
                        if independent[symbol]["status"] == "PASSED"
                        else {}
                    ),
                },
                "evidence_class": "CAPTURE_TIME_SNAPSHOT",
                "evidence_layer": "ACCOUNT_LIVE",
                "generation_id": generation_id,
                "mapping_status": mapping_status,
                "mark_price": format(price, "f"),
                "market_value": {
                    "currency": "USD",
                    "status": "AVAILABLE",
                    "value": format(values[symbol], "f"),
                },
                "provider_id": _QUANTBASE,
                "quantity": format(quantity, "f"),
                "record_id": f"quantbase:position:{source_id}",
                "security_id": "security-quantbase-"
                + hashlib.sha256(f"quantbase:{symbol}".encode()).hexdigest()[:24],
                "snapshot_price": (
                    None if rolled_evidence is not None else format(price, "f")
                ),
                "source_artifact_id": artifact_id,
                "source_record_id": source_id,
                "strategy_id": strategy_id,
                "symbol": symbol,
                "value_basis": (
                    "ROLLED_BACK_ORDER_REPLAY_SCALED_TO_STRATEGY_NAV_AT_CUTOFF"
                    if rolled_evidence is not None
                    else "DERIVED_FROM_STRATEGY_NAV_AT_CUTOFF"
                    if derived
                    else "CAPTURE_TIME_SNAPSHOT_VALUE"
                ),
            }
        )
    return rows


def _quantbase_capital_anchors(
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Admit Quantbase strategy funding without inventing external cash flow.

    A filled fund BUY is an economic strategy allocation.  The dashboard's
    cost-basis increase supplies its later NAV-recognition date, but must not
    overwrite the source activity date or turn the allocation into an
    account-external deposit.

    The allocation's economic moment is the last fill of the fund orders it
    created (order ``transaction`` = allocation ``id``).  That exact timestamp
    is the money-weighted cash date, and the recognizing NAV must be the first
    dashboard value after it; an allocation without its fills fails closed.
    """
    account_id = _CSV_FACT_ACCOUNT[_QUANTBASE]
    run_id = _run_id(
        _object(catalog.get("legacy_lineage"), "quantbase.legacy_lineage").get(
            "run_id"
        ),
        "quantbase.legacy_lineage.run_id",
    )
    run_root = root / "source-runs" / run_id / "artifacts"
    price_rel = Path(_QUANTBASE_PRICEHISTORY)
    price_artifact = _find_manifest_artifact(
        manifest, f"source/{price_rel.as_posix()}", "quantbase Volatis pricehistory"
    )
    price_rows = _verified_csv_rows(
        _exact_file(run_root, price_rel, "quantbase Volatis pricehistory"),
        price_artifact.sha256,
        {"time", "cost_basis", "value"},
        "quantbase Volatis pricehistory",
    )
    activity_rel = Path("csv/account_activity.csv")
    activity_artifact = _find_manifest_artifact(
        manifest, f"source/{activity_rel.as_posix()}", "quantbase account activity"
    )
    activity_rows = _verified_csv_rows(
        _exact_file(run_root, activity_rel, "quantbase account activity"),
        activity_artifact.sha256,
        {
            "activity_type",
            "amount",
            "filled_at",
            "fund",
            "id",
            "is_rebalance",
            "time",
            "transaction",
            "type",
        },
        "quantbase account activity",
    )
    fund_id = _quantbase_fund_id(activity_rows)
    order_fills: dict[str, list[datetime]] = defaultdict(list)
    for row in activity_rows:
        filled_at = str(row.get("filled_at") or "").strip()
        transaction = str(row.get("transaction") or "").strip()
        if (
            row.get("activity_type") != "order"
            or row.get("fund") != fund_id
            or not filled_at
            or not transaction
        ):
            continue
        order_fills[transaction].append(
            datetime.fromisoformat(
                _utc_timestamp(filled_at, "quantbase order filled_at").replace(
                    "Z", "+00:00"
                )
            )
        )

    for row in activity_rows:
        if (
            row.get("activity_type") != "filled_txn"
            or row.get("fund") != fund_id
            or str(row.get("is_rebalance") or "").lower() != "false"
            or str(row.get("type") or "").upper() != "SELL"
        ):
            continue
        # Fee-funded sales are retained strategy costs, already reflected in
        # net fund NAV.  A different sale may be an investor withdrawal, but
        # the current anchor contract has no source-typed withdrawal fact: it
        # must stop rather than silently become a zero flow.
        if str(row.get("created_to_cover_fees") or "").strip().lower() != "true":
            raise ProviderLedgerError(
                "quantbase non-fee fund sell requires admitted withdrawal"
            )

    contributions: list[tuple[datetime, Decimal, datetime]] = []
    for row in activity_rows:
        if (
            row["activity_type"] != "filled_txn"
            or row["fund"] != fund_id
            or row["is_rebalance"].lower() != "false"
        ):
            continue
        amount = _observed_decimal(row["amount"], "quantbase activity amount")
        if amount is None or amount <= 0 or row["type"].upper() != "BUY":
            continue
        try:
            observed = datetime.fromisoformat(row["time"].replace("Z", "+00:00"))
        except ValueError as exc:
            raise ProviderLedgerError(
                "quantbase activity timestamp is invalid"
            ) from exc
        if financial_cutoff is not None and observed.date() > financial_cutoff:
            _excluded_source_row(
                cutoff_findings,
                "quantbase",
                "capital_anchors",
                activity_artifact.artifact_id,
                row,
                observed.date(),
                financial_cutoff,
            )
            continue
        fills = order_fills.get(str(row.get("id") or "").strip())
        if not fills:
            raise ProviderLedgerError(
                "quantbase capital allocation lacks its order fill timestamp"
            )
        contributions.append((observed, amount, max(fills)))
    contributions.sort(key=lambda item: item[0])

    history: list[tuple[date, Decimal, Decimal | None]] = []
    for row in price_rows:
        cost_basis = _observed_decimal(row.get("cost_basis"), "quantbase cost basis")
        if cost_basis is None or cost_basis < 0:
            continue
        day = _quantbase_day(row["time"], "quantbase Volatis time")
        if financial_cutoff is not None and day > financial_cutoff:
            _excluded_source_row(
                cutoff_findings,
                "quantbase",
                "nav_observations",
                price_artifact.artifact_id,
                row,
                day,
                financial_cutoff,
            )
            continue
        history.append(
            (
                day,
                cost_basis,
                _observed_decimal(row.get("value"), "quantbase Volatis value"),
            )
        )
    history.sort(key=lambda item: item[0])

    pending: list[tuple[datetime, Decimal, datetime]] = []
    contribution_index = 0
    previous_cost_basis = Decimal(0)
    booked_anchors: list[tuple[datetime, Decimal, date, Decimal, datetime]] = []
    tolerance = Decimal("0.02")
    for day, cost_basis, nav_value in history:
        while (
            contribution_index < len(contributions)
            and contributions[contribution_index][0].date() <= day
        ):
            pending.append(contributions[contribution_index])
            contribution_index += 1
        delta = cost_basis - previous_cost_basis
        if delta > tolerance and pending:
            running = Decimal(0)
            matched_count = 0
            for index, (_timestamp, amount, _fill) in enumerate(pending):
                running += amount
                if abs(running - delta) <= tolerance:
                    matched_count = index + 1
                    break
                if running > delta + tolerance:
                    break
            if matched_count:
                if nav_value is None or nav_value <= 0:
                    raise ProviderLedgerError(
                        "quantbase capital recognition lacks a positive NAV"
                    )
                booked_anchors.extend(
                    (timestamp, amount, day, nav_value, fill)
                    for timestamp, amount, fill in pending[:matched_count]
                )
                pending = pending[matched_count:]
        previous_cost_basis = cost_basis
    if contribution_index != len(contributions) or pending:
        raise ProviderLedgerError("quantbase capital additions do not reconcile")

    history_days = [day for day, _cost_basis, _value in history]
    anchors: list[dict[str, Any]] = []
    for index, (timestamp, amount, recognition_day, nav_value, fill) in enumerate(
        sorted(booked_anchors, key=lambda item: item[0])
    ):
        event_day = timestamp.date()
        if (
            min((day for day in history_days if day > fill.date()), default=None)
            != recognition_day
        ):
            raise ProviderLedgerError(
                "quantbase capital recognition is not the first NAV after its fill"
            )
        # Keep the activity timestamp as the economic capital date, but map
        # against the first dashboard NAV that recognizes the allocation.
        strategy_id, mapping_status = _mapped_strategy_for_account(
            account_id, recognition_day, accounts, strategies, assignments
        )
        anchor: dict[str, Any] = {
            "account_id": account_id,
            "amount": {
                "currency": "USD",
                "status": "AVAILABLE",
                "value": format(amount.normalize(), "f"),
            },
            "capital_type": (
                "OPENING_CAPITAL_ANCHOR"
                if index == 0
                else "STRATEGY_CAPITAL_ALLOCATION"
            ),
            "economic_fill_timestamp": fill.isoformat(),
            "event_date": event_day.isoformat(),
            "evidence_layer": "ACCOUNT_LIVE",
            "generation_id": generation_id,
            "mapping_basis": "RECONCILED_PROVIDER_STRATEGY_CAPITAL",
            "mapping_status": mapping_status,
            "nav_recognition_date": recognition_day.isoformat(),
            "nav_source_artifact_id": f"source/{price_rel.as_posix()}",
            "provider_id": "quantbase",
            "record_id": f"quantbase-capital-anchor:{timestamp.isoformat()}",
            "source_artifact_id": f"source/{activity_rel.as_posix()}",
            "source_record_id": timestamp.isoformat(),
            "strategy_id": strategy_id,
        }
        if index == 0:
            anchor["opening_nav"] = {
                "currency": "USD",
                "status": "AVAILABLE",
                "value": format(nav_value.normalize(), "f"),
            }
        anchors.append(anchor)
    return anchors


def _quantbase_flows(
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Project completed linked-Alpaca cash transfers as account flows.

    Quantbase fund BUY/SELL rows are investment allocations.  They never
    enter this account funding projection.  The captured linked account is an
    Alpaca fiat account; the retained amount/amount_cents pair and Alpaca's
    accepted USD account unit establish USD without applying any crypto parity.
    """
    account_id = _CSV_FACT_ACCOUNT[_QUANTBASE]
    run_id = _run_id(
        _object(catalog.get("legacy_lineage"), "quantbase.legacy_lineage").get(
            "run_id"
        ),
        "quantbase.legacy_lineage.run_id",
    )
    activity_rel = Path("csv/account_activity.csv")
    artifact = _find_manifest_artifact(
        manifest,
        f"source/{activity_rel.as_posix()}",
        "quantbase account activity",
    )
    rows = _verified_csv_rows(
        _exact_file(
            root / "source-runs" / run_id / "artifacts",
            activity_rel,
            "quantbase account activity",
        ),
        artifact.sha256,
        {
            "activity_type",
            "amount",
            "amount_cents",
            "created_at",
            "destination_account_id",
            "id",
            "origin_account_id",
            "status",
            "type",
        },
        "quantbase account activity",
    )
    selected: dict[str, tuple[str, Mapping[str, str], datetime]] = {}
    for row in rows:
        transfer_type = str(row.get("type") or "").upper()
        if (
            row.get("activity_type") != "transfer"
            or transfer_type not in {"DEPOSIT", "WITHDRAWAL"}
            or row.get("status") != "C"
        ):
            continue
        try:
            timestamp = datetime.fromisoformat(
                _text(row.get("created_at"), "quantbase transfer created_at").replace(
                    "Z", "+00:00"
                )
            )
        except ValueError as exc:
            raise ProviderLedgerError(
                "quantbase transfer timestamp is invalid"
            ) from exc
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ProviderLedgerError("quantbase transfer timestamp is invalid")
        if financial_cutoff is not None and timestamp.date() > financial_cutoff:
            _excluded_source_row(
                cutoff_findings,
                "quantbase",
                "flows",
                artifact.artifact_id,
                row,
                timestamp.date(),
                financial_cutoff,
                original_source_dates={"created_at": row["created_at"]},
            )
            continue
        source_id = _text(row.get("id"), "quantbase transfer id")
        row_sha256 = hashlib.sha256(canonical_json_bytes(dict(row))).hexdigest()
        duplicate = selected.get(source_id)
        if duplicate is not None:
            if duplicate[0] != row_sha256:
                raise ProviderLedgerError("conflicting duplicate Quantbase transfer id")
            continue
        selected[source_id] = (row_sha256, row, timestamp)

    projected: list[dict[str, Any]] = []
    linked_account_ids: set[str] = set()
    for source_id, (row_sha256, selected_row, timestamp) in selected.items():
        transfer_type = str(selected_row["type"]).upper()
        amount = _observed_decimal(
            selected_row.get("amount"), "quantbase transfer amount"
        )
        cents = _observed_decimal(
            selected_row.get("amount_cents"), "quantbase transfer amount_cents"
        )
        if (
            amount is None
            or cents is None
            or amount <= 0
            or cents != cents.to_integral_value()
            or cents != amount * 100
        ):
            raise ProviderLedgerError("quantbase transfer amount units differ")
        provider_account_id = _text(
            selected_row.get(
                "destination_account_id"
                if transfer_type == "DEPOSIT"
                else "origin_account_id"
            ),
            "quantbase linked Alpaca account",
        )
        linked_account_ids.add(provider_account_id)
        if len(linked_account_ids) != 1:
            raise ProviderLedgerError("Quantbase linked Alpaca account scope differs")
        if account_id not in accounts:
            raise ProviderLedgerError("quantbase transfer account is unknown")
        signed = amount if selected_row["type"].upper() == "DEPOSIT" else -amount
        projected.append(
            {
                "account_id": account_id,
                "amount": {
                    "currency": "USD",
                    "status": "AVAILABLE",
                    "value": format(signed.normalize(), "f"),
                },
                "capital_disposition": "EXTERNAL_CAPITAL",
                "event_date": timestamp.date().isoformat(),
                "evidence_layer": "ACCOUNT_LIVE",
                "flow_type": "DEPOSIT_OR_WITHDRAWAL",
                "generation_id": generation_id,
                "mapping_basis": "COMPLETED_ALPACA_ACCOUNT_TRANSFER_USD",
                "mapping_status": "UNMAPPED",
                "provider_account_scope": "ACCOUNT_ONLY",
                "provider_account_id_sha256": hashlib.sha256(
                    provider_account_id.encode("utf-8")
                ).hexdigest(),
                "provider_id": "quantbase",
                "record_id": f"quantbase-flow:{source_id}",
                "source_artifact_id": f"source/{activity_rel.as_posix()}",
                "source_record_id": source_id,
                "source_row_sha256": row_sha256,
                "source_timestamp": timestamp.isoformat(),
                "strategy_id": None,
            }
        )
    projected.sort(key=lambda row: (str(row["event_date"]), str(row["record_id"])))
    return projected


# A fee journal is covered by an in-fund fee sell of the same month and amount
# (a sell is sized in whole fund units, so it differs from the journal by a
# rounding): the window and the relative tolerance are the declared matching rule.
_QUANTBASE_FEE_MATCH_DAYS: Final = 31
# Provider bookkeeping fields (alert and failure timestamps) the activity API began returning,
# null on every item of the 2026-11-09 capture; the converter's fixed schema drops them.
_QUANTBASE_NULL_DRIFT_FIELDS: Final = frozenset(
    {
        "failure_notice_claimed_at",
        "failure_notified_at",
        "first_failed_at",
        "pending_sell_wait_alerted_at",
    }
)
_QUANTBASE_FEE_MATCH_TOLERANCE: Final = Decimal("0.025")
_QUANTBASE_COST_JOURNAL_TYPES: Final = frozenset({"PARTNER_SUB_FEE", "AUM_FEE"})


def _quantbase_cash_activity(
    provider_id: str,
    generation_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    financial_cutoff: date | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Admit the Quantbase account-cash facts the fund NAV does not carry (#536).

    Dividends are paid to account cash and are not in the fund NAV.  A dividend
    belongs to the fund that traded its symbol when exactly one fund did; a
    symbol traded by several funds is left unattributed, never split by guess.
    A subscription or AUM fee journal is paid either by an in-fund fee sell
    (already inside the fund NAV) or from account cash, decided by matching it
    to a fee-funded sell of the same month and amount.  Fee-funded sells are
    retained strategy costs.  An AUM fee is an account-level cost.
    """

    account_id = _CSV_FACT_ACCOUNT[provider_id]
    run_id = _run_id(
        _object(catalog.get("legacy_lineage"), "quantbase.legacy_lineage").get(
            "run_id"
        ),
        "quantbase.legacy_lineage.run_id",
    )
    activity_rel = Path("csv/account_activity.csv")
    artifact = _find_manifest_artifact(
        manifest, f"source/{activity_rel.as_posix()}", "quantbase account activity"
    )
    rows = _verified_csv_rows(
        _exact_file(
            root / "source-runs" / run_id / "artifacts",
            activity_rel,
            "quantbase account activity",
        ),
        artifact.sha256,
        # Columns a capture may lack (symbol, date, created_to_cover_fees) are
        # read where a row type needs them, so an older capture still loads.
        {"activity_type", "amount", "created_at", "fund", "id", "time", "type"},
        "quantbase account activity",
    )
    source_artifact_id = f"source/{activity_rel.as_posix()}"
    fund_id = _quantbase_fund_id(rows)

    def timestamp(value: object, name: str) -> datetime:
        return datetime.fromisoformat(
            _utc_timestamp(value, name).replace("Z", "+00:00")
        )

    # Symbol ownership uses only orders filled on or before the financial
    # cutoff, so evidence after it never decides a dividend's fund.
    funds_by_symbol: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        symbol = str(row.get("symbol") or "").strip()
        filled_at = str(row.get("filled_at") or "").strip()
        if (
            row.get("activity_type") == "order"
            and symbol
            and symbol != "$USD"
            and filled_at
            and (
                financial_cutoff is None
                or timestamp(filled_at, "quantbase order filled_at").date()
                <= financial_cutoff
            )
        ):
            funds_by_symbol[symbol].add(str(row.get("fund") or "").strip())

    def amount_object(value: Decimal) -> dict[str, str]:
        return {
            "currency": "USD",
            "status": "AVAILABLE",
            "value": format(value.normalize(), "f"),
        }

    def excluded(row: Mapping[str, str], day: date) -> bool:
        if financial_cutoff is not None and day > financial_cutoff:
            _excluded_source_row(
                cutoff_findings,
                provider_id,
                "transactions",
                artifact.artifact_id,
                row,
                day,
                financial_cutoff,
            )
            return True
        return False

    def mapped(fund: str | None, day: date) -> tuple[str | None, str]:
        if fund != fund_id:
            return None, "UNMAPPED"
        return _mapped_strategy_for_account(
            account_id, day, accounts, strategies, assignments
        )

    def record(
        kind: str,
        source_id: str,
        day: date,
        amount: Decimal,
        fund: str | None,
        **extra: Any,
    ) -> dict[str, Any]:
        strategy_id, mapping_status = mapped(fund, day)
        return {
            "account_id": account_id,
            "amount": amount_object(amount),
            "event_date": day.isoformat(),
            "evidence_layer": "ACCOUNT_LIVE",
            "fund_id": fund,
            "generation_id": generation_id,
            "kind": kind,
            "mapping_status": mapping_status,
            "provider_id": provider_id,
            "record_id": f"quantbase-cash-activity:{kind}:{source_id}",
            "source_artifact_id": source_artifact_id,
            "source_record_id": source_id,
            "strategy_id": strategy_id,
            **extra,
        }

    projected: list[dict[str, Any]] = []
    fee_sells: list[tuple[datetime, Decimal, str, dict[str, Any]]] = []
    for row in rows:
        if (
            row.get("activity_type") != "filled_txn"
            or str(row.get("type") or "").upper() != "SELL"
            or str(row.get("created_to_cover_fees") or "").strip().lower() != "true"
        ):
            continue
        fund = str(row.get("fund") or "").strip()
        observed = timestamp(row.get("time"), "quantbase fee sell time")
        if excluded(row, observed.date()):
            continue
        magnitude = _observed_decimal(row.get("amount"), "quantbase fee sell amount")
        if magnitude is None:
            raise ProviderLedgerError("quantbase fee sell amount is unavailable")
        magnitude = abs(magnitude)
        source_id = _text(row.get("id"), "quantbase fee sell id")
        fee_row = record(
            "FEE_FUNDING_SELL",
            source_id,
            observed.date(),
            -magnitude,
            fund,
            cost_basis="IN_FUND_FEE_SELL_RETAINED_STRATEGY_COST",
            in_fund_nav=True,
        )
        projected.append(fee_row)
        fee_sells.append((observed, magnitude, source_id, fee_row))

    journals: list[tuple[Mapping[str, str], str, datetime, Decimal, str]] = []
    for row in sorted(
        (r for r in rows if r.get("activity_type") == "journal"),
        key=lambda item: (str(item.get("created_at")), str(item.get("id"))),
    ):
        journal_type = str(row.get("type") or "").upper()
        if journal_type not in _QUANTBASE_COST_JOURNAL_TYPES:
            continue
        created = timestamp(row.get("created_at"), "quantbase journal created_at")
        if excluded(row, created.date()):
            continue
        amount = _observed_decimal(row.get("amount"), "quantbase journal amount")
        if amount is None or amount <= 0:
            raise ProviderLedgerError("quantbase fee journal amount is invalid")
        journals.append(
            (row, journal_type, created, amount, _text(row.get("id"), "journal id"))
        )
    # Pair journals with fee-funded sells globally: a maximum matching over the
    # candidate pairs (closest amount first), so a sell is orphaned only when no
    # one-to-one pairing covers it.
    candidates: list[list[int]] = []
    for _row, _type, created, amount, _source in journals:
        pairs = sorted(
            (abs(amount - sell_amount), index)
            for index, (fill_time, sell_amount, _sell_id, _fee_row) in enumerate(
                fee_sells
            )
            if abs((fill_time - created).days) <= _QUANTBASE_FEE_MATCH_DAYS
            and abs(amount - sell_amount) <= _QUANTBASE_FEE_MATCH_TOLERANCE * amount
        )
        candidates.append([index for _difference, index in pairs])
    journal_for_sell: dict[int, int] = {}

    def augment(journal_index: int, seen: set[int]) -> bool:
        for sell_index in candidates[journal_index]:
            if sell_index in seen:
                continue
            seen.add(sell_index)
            if sell_index not in journal_for_sell or augment(
                journal_for_sell[sell_index], seen
            ):
                journal_for_sell[sell_index] = journal_index
                return True
        return False

    for journal_index in range(len(journals)):
        augment(journal_index, set())
    sell_for_journal = {value: key for key, value in journal_for_sell.items()}
    used = {fee_sells[index][2] for index in journal_for_sell}
    for journal_index, (_row, journal_type, created, amount, source_id) in enumerate(
        journals
    ):
        funding: dict[str, Any] = {"funding": "ACCOUNT_CASH"}
        if journal_index in sell_for_journal:
            funding = {
                "funding": "IN_FUND_SELL",
                "funded_by_record_id": fee_sells[sell_for_journal[journal_index]][3][
                    "record_id"
                ],
            }
        if journal_type == "AUM_FEE":
            # An account-level cost: it belongs to no single fund.
            projected.append(
                record(
                    "FEE_JOURNAL:AUM_FEE",
                    source_id,
                    created.date(),
                    -amount,
                    None,
                    scope="ACCOUNT_LEVEL_NOT_ATTRIBUTABLE_TO_A_FUND",
                    **funding,
                )
            )
        else:
            projected.append(
                record(
                    "FEE_JOURNAL:PARTNER_SUB_FEE",
                    source_id,
                    created.date(),
                    -amount,
                    fund_id,
                    **funding,
                )
            )
    if any(sell[2] not in used for sell in fee_sells):
        raise ProviderLedgerError("quantbase fee-funded sell lacks its fee journal")

    for row in rows:
        if row.get("activity_type") != "dividend":
            continue
        day = timestamp(row.get("date"), "quantbase dividend date").date()
        if excluded(row, day):
            continue
        amount = _observed_decimal(row.get("amount"), "quantbase dividend amount")
        if amount is None or amount <= 0:
            raise ProviderLedgerError("quantbase dividend amount is invalid")
        symbol = _text(row.get("symbol"), "quantbase dividend symbol")
        holders = funds_by_symbol.get(symbol, set())
        dividend_fund = next(iter(holders)) if len(holders) == 1 else None
        projected.append(
            record(
                "DIVIDEND",
                _text(row.get("id"), "quantbase dividend id"),
                day,
                amount,
                dividend_fund,
                fund_attribution_basis=(
                    "SYMBOL_TRADED_BY_EXACTLY_ONE_FUND"
                    if dividend_fund is not None
                    else "UNATTRIBUTED_SYMBOL_NOT_TRADED_BY_EXACTLY_ONE_FUND"
                ),
                in_fund_nav=False,
                symbol=symbol,
            )
        )
    projected.sort(key=lambda item: (str(item["event_date"]), str(item["record_id"])))
    return projected


def _load_spec(path: Path) -> dict[str, Any]:
    spec = _load_json(path, "provider-ledger spec")
    base_keys = {
        "as_of_date",
        "output_root",
        "provenance",
        "providers",
        "schema_version",
        "strategy_inputs",
        "strategy_provider_map",
    }
    version = spec.get("schema_version")
    expected = base_keys | ({"financial_mvp"} if version == SCHEMA_VERSION else set())
    allowed = {frozenset(expected)}
    if version == SCHEMA_VERSION:
        optional = (
            "portfolio_fx_rates",
            "run_observation",
            "account_roles",
            "quantbase_fill_closes",
            "quantbase_position_closes",
            "quantbase_rollback",
            "zero_financing_observations",
            "schwab_gross_exposure",
            "schwab_margin_interest",
            "event_completeness_declaration",
            "quantbase_retired_capture",
        )
        allowed.update(
            frozenset({*expected, *subset})
            for size in range(len(optional) + 1)
            for subset in itertools.combinations(optional, size)
        )
    if frozenset(spec) not in allowed or version not in {1, SCHEMA_VERSION}:
        raise ProviderLedgerError("provider-ledger spec keys or version differ")
    if version == 1:
        paths = {
            "contract": REPOSITORY_ROOT
            / "contracts"
            / "portfolio-financial-mvp-source-v1.json",
            "registry": REPOSITORY_ROOT
            / "docs"
            / "analytics"
            / "current-strategy-decomposition-plan.json",
            "schema": REPOSITORY_ROOT
            / "schemas"
            / "portfolio"
            / "financial-mvp-source-contract.schema.json",
        }
        financial_mvp: dict[str, str] = {}
        for name, value in paths.items():
            financial_mvp[f"{name}_path"] = str(value)
            financial_mvp[f"{name}_sha256"] = hash_file(value)[0]
        spec = {**spec, "financial_mvp": financial_mvp}
        spec["schema_version"] = SCHEMA_VERSION
    _day(spec["as_of_date"], "spec.as_of_date")
    providers = _object(spec["providers"], "providers")
    if set(providers) != set(_PROVIDER_CATALOGS):
        raise ProviderLedgerError(
            "provider-ledger spec must name every current provider"
        )
    return spec


def _financial_mvp_module() -> Any:
    """Load the exact repository validator without trusting import state."""

    module_path = (
        Path(__file__).resolve().with_name("portfolio_financial_mvp_contract.py")
    )
    module_name = "_provider_ledger_financial_mvp_contract"
    loaded = sys.modules.get(module_name)
    if loaded is not None:
        if Path(str(getattr(loaded, "__file__", ""))).resolve() != module_path:
            raise ProviderLedgerError("financial MVP validator origin differs")
        return loaded
    module_spec = importlib.util.spec_from_file_location(module_name, module_path)
    if module_spec is None or module_spec.loader is None:
        raise ProviderLedgerError("financial MVP validator is unavailable")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_name] = module
    try:
        module_spec.loader.exec_module(module)
    except Exception as exc:
        sys.modules.pop(module_name, None)
        raise ProviderLedgerError("financial MVP validator failed to load") from exc
    return module


def _financial_mvp_authority(spec: Mapping[str, Any]) -> dict[str, Any]:
    """Verify and load the accepted product, census, and source authority."""

    ref = _object(spec["financial_mvp"], "financial_mvp")
    expected = {
        "contract_path",
        "contract_sha256",
        "registry_path",
        "registry_sha256",
        "schema_path",
        "schema_sha256",
    }
    if set(ref) != expected:
        raise ProviderLedgerError("financial MVP reference keys differ")
    contract, contract_sha256, _ = _verified_json(
        Path(_text(ref["contract_path"], "financial_mvp.contract_path")).resolve(),
        ref["contract_sha256"],
        "financial MVP contract",
    )
    registry, _, _ = _verified_json(
        Path(_text(ref["registry_path"], "financial_mvp.registry_path")).resolve(),
        ref["registry_sha256"],
        "financial MVP strategy registry",
    )
    schema, _, _ = _verified_json(
        Path(_text(ref["schema_path"], "financial_mvp.schema_path")).resolve(),
        ref["schema_sha256"],
        "financial MVP schema",
    )
    module = _financial_mvp_module()
    try:
        errors = module.schema_errors(schema, contract, schema)
        if errors:
            raise ProviderLedgerError(
                "financial MVP schema validation failed: " + "; ".join(errors[:10])
            )
        module.validate_contract(contract, registry=registry)
        semantic_digest = module.contract_digest(contract)
        census_sha256 = module.census_digest(contract["current_census"])
    except ProviderLedgerError:
        raise
    except Exception as exc:
        raise ProviderLedgerError("financial MVP contract is invalid") from exc
    sources = {
        str(item.get("source_id")): item
        for item in _objects(contract.get("source_segments"), "source_segments")
    }
    if not set(_PROVIDER_SOURCE_SEGMENTS.values()).issubset(sources):
        raise ProviderLedgerError("financial MVP provider source set differs")
    authority = {
        "census_id": _text(
            _object(contract["current_census"], "current_census").get("census_id"),
            "current_census.census_id",
        ),
        "census_sha256": census_sha256,
        "contract": contract,
        "contract_raw_sha256": contract_sha256,
        "contract_semantic_sha256": semantic_digest,
        "product_id": _text(contract["product"].get("product_id"), "product_id"),
        "product_version": _text(
            contract["product"].get("product_version"), "product_version"
        ),
        "sources": sources,
    }
    if "run_observation" in spec:
        observation_ref = _object(spec["run_observation"], "run_observation")
        if set(observation_ref) != {"path", "sha256", "size_bytes"}:
            raise ProviderLedgerError("run observation reference keys differ")
        if (
            isinstance(observation_ref["size_bytes"], bool)
            or not isinstance(observation_ref["size_bytes"], int)
            or observation_ref["size_bytes"] < 1
        ):
            raise ProviderLedgerError("run observation size is invalid")
        observation_path = _absolute_regular_path(
            observation_ref["path"], "run_observation.path"
        )
        observation, observation_sha256, observation_size = _verified_json(
            observation_path,
            observation_ref["sha256"],
            "run observation",
        )
        if observation_size != observation_ref["size_bytes"]:
            raise ProviderLedgerError("run observation size differs")
        if (
            set(observation)
            != {
                "schema_version",
                "policy_contract_sha256",
                "financial_cutoff",
                "captured_at_utc",
                "providers",
            }
            or observation.get("schema_version") != 1
        ):
            raise ProviderLedgerError("run observation keys or version differ")
        if observation.get("policy_contract_sha256") != contract_sha256:
            raise ProviderLedgerError("run observation policy contract differs")
        if _day(observation.get("financial_cutoff"), "run observation cutoff") != _day(
            spec["as_of_date"], "spec.as_of_date"
        ):
            raise ProviderLedgerError("run observation cutoff differs from ledger")
        _utc_timestamp(observation.get("captured_at_utc"), "run observation capture")
        selected = _object(observation.get("providers"), "run observation providers")
        configured = _object(spec["providers"], "providers")
        if set(selected) != set(_PROVIDER_CATALOGS):
            raise ProviderLedgerError("run observation provider set differs")
        for provider_id in sorted(_PROVIDER_CATALOGS):
            selection = _object(selected[provider_id], f"{provider_id} observation")
            expected_selection = {
                "root",
                "generation_id",
                "manifest_sha256",
                "catalog_sha256",
                "qualification",
                "generation_as_of_date",
                "finalized_through",
                "finality_evidence",
            }
            if set(selection) != expected_selection:
                raise ProviderLedgerError(
                    f"{provider_id} run observation selection keys differ"
                )
            provider_ref = _object(configured[provider_id], f"providers.{provider_id}")
            if {
                key: selection[key]
                for key in (
                    "root",
                    "generation_id",
                    "manifest_sha256",
                    "catalog_sha256",
                    "qualification",
                )
            } != provider_ref:
                raise ProviderLedgerError(
                    f"{provider_id} run observation selection differs"
                )
            _absolute_path(selection["root"], f"{provider_id} observation root")
            _run_id(selection["generation_id"], f"{provider_id} observation generation")
            _day(
                selection["generation_as_of_date"],
                f"{provider_id} observation generation date",
            )
            _day(selection["finalized_through"], f"{provider_id} observation finality")
            _observed_provider_selection(
                observation,
                provider_id,
                provider_ref,
                _day(spec["as_of_date"], "spec.as_of_date"),
            )
        authority["run_observation"] = observation
        authority["run_observation_path"] = str(observation_path)
        # The receipt records the path-normalized identity, never the raw bytes' hash.
        identity_sha256, identity_size = run_observation_identity(observation)
        authority["run_observation_sha256"] = identity_sha256
        authority["run_observation_size_bytes"] = identity_size
        authority["run_observation_raw_sha256"] = observation_sha256
    return authority


def _provenance(spec: Mapping[str, Any]) -> tuple[dict[str, Any], SourceArtifact]:
    ref = _object(spec["provenance"], "provenance")
    if set(ref) != {"catalog_path", "catalog_sha256", "generation_id"}:
        raise ProviderLedgerError("provenance reference keys differ")
    path = Path(_text(ref["catalog_path"], "provenance.catalog_path")).resolve()
    catalog, digest, size = _verified_json(
        path, ref["catalog_sha256"], "provenance catalog"
    )
    if catalog.get("generation_id") not in {None, ref["generation_id"]}:
        raise ProviderLedgerError("provenance generation identity differs")
    as_of = _day(catalog.get("as_of_date"), "provenance.as_of_date")
    artifact = SourceArtifact(
        artifact_id="portfolio/provenance.json",
        sha256=digest,
        size_bytes=size,
        as_of_date=as_of,
        schema_name="portfolio-provenance-catalog",
        schema_version="1",
    )
    return catalog, artifact


def _selected_finality_sources(
    provider_id: str, selected: Mapping[str, Any]
) -> tuple[GenerationManifest, dict[str, Any], Path]:
    root = _absolute_path(selected["root"], "selected provider root")
    generation = root / "generations" / _run_id(selected["generation_id"], "generation")
    manifest, _, _ = _manifest(
        _absolute_regular_path(
            str(generation / "generation.json"), "selected manifest"
        ),
        selected["manifest_sha256"],
        "selected manifest",
    )
    catalog, digest, size = _verified_json(
        _absolute_regular_path(
            str(generation / _PROVIDER_CATALOGS[provider_id][0]), "selected catalog"
        ),
        selected["catalog_sha256"],
        "selected catalog",
    )
    if (
        manifest.generation_id != selected["generation_id"]
        or manifest.as_of_date.isoformat() != selected["generation_as_of_date"]
        or manifest.verification is not VerificationStatus.VERIFIED
        or not any(
            a.sha256 == digest and a.size_bytes == size for a in manifest.artifacts
        )
    ):
        raise ProviderLedgerError("selected finality generation binding differs")
    return manifest, catalog, root


def _bound_source_bytes(
    manifest: GenerationManifest, artifact_id: str, path: Path
) -> bytes:
    artifact = _find_manifest_artifact(manifest, artifact_id, "finality source")
    content, _, size = _verified_evidence_bytes(
        _absolute_regular_path(str(path), "finality source"),
        artifact.sha256,
        "finality source",
    )
    if size != artifact.size_bytes:
        raise ProviderLedgerError("finality source size differs")
    return content


def _schwab_finality_values(
    catalog: Mapping[str, Any],
    artifact_id: str,
    account_id: str | None = None,
) -> dict[date, Decimal]:
    rows = [
        row
        for row in _objects(catalog.get("nav_observations"), "Schwab NAV")
        if row.get("source_artifact_id") == artifact_id
    ]
    accounts = {str(row.get("account_id")) for row in rows}
    if len(accounts) != 1 or (account_id is not None and accounts != {account_id}):
        raise ProviderLedgerError("schwab finality account scope differs")
    values = {
        _day(row["as_of_date"], "Schwab NAV date"): _decimal(
            _object(row["nav"], "Schwab NAV")["value"], "Schwab NAV value"
        )
        for row in rows
    }
    if len(values) != len(rows):
        raise ProviderLedgerError("schwab finality duplicate native labels")
    return values


class _FinalityContext(NamedTuple):
    """Everything a provider's finality check reads, derived once by the dispatcher."""

    selected: Mapping[str, Any]
    path: Path
    content: bytes
    digest: str
    size: int
    manifest: GenerationManifest
    catalog: Mapping[str, Any]
    root: Path
    end: date
    result: dict[str, Any]
    evidence: Mapping[str, Any]


class _FinalityValidator(NamedTuple):
    check: Callable[[_FinalityContext], dict[str, Any]]
    json_evidence: bool


def _finality_finite(ctx: _FinalityContext) -> dict[str, Any]:
    """Finite static sources bind the selected manifest."""

    selected, digest, result = ctx.selected, ctx.digest, ctx.result
    if digest != selected["manifest_sha256"]:
        raise ProviderLedgerError("finite finality must bind the selected manifest")
    result["basis"] = "FINITE_SELECTED_MANIFEST_BOUNDARY"
    return result


def _finality_ibkr(ctx: _FinalityContext) -> dict[str, Any]:
    """IBKR: the native Flex statement label."""

    path, digest, size, manifest, catalog, end, result = (
        ctx.path,
        ctx.digest,
        ctx.size,
        ctx.manifest,
        ctx.catalog,
        ctx.end,
        ctx.result,
    )
    from quant_engine.ibkr.flex import parse_flex_file

    artifacts = [
        a for a in manifest.artifacts if a.sha256 == digest and a.size_bytes == size
    ]
    if len(artifacts) != 1:
        raise ProviderLedgerError(
            "ibkr finality statement is not a selected source artifact"
        )
    try:
        document = parse_flex_file(path, artifact_id=artifacts[0].artifact_id)
    except ValueError as exc:
        raise ProviderLedgerError("ibkr finality native statement is invalid") from exc
    statements = document.statements
    rows = [
        r
        for r in _objects(catalog.get("nav_observations"), "ibkr NAV")
        if r.get("source_artifact_id") == artifacts[0].artifact_id
    ]
    if (
        not rows
        or len({(s.raw_account_id, s.report_date) for s in statements})
        != len(statements)
        or any(s.report_date != end for s in statements)
        or len({r.get("account_id") for r in rows}) != len(rows)
        or any(_day(r.get("as_of_date"), "ibkr NAV date") != end for r in rows)
    ):
        raise ProviderLedgerError("ibkr finality statement account/date scope differs")
    native = sorted((s.base_currency, s.nav) for s in statements)
    normalized = sorted(
        (str(r["nav"]["currency"]), _decimal(r["nav"]["value"], "ibkr NAV"))
        for r in rows
    )
    source_accounts = {
        r["account_id"] for r in _objects(catalog.get("accounts"), "ibkr accounts")
    }
    if native != normalized or not {r["account_id"] for r in rows}.issubset(
        source_accounts
    ):
        raise ProviderLedgerError("ibkr finality native NAV/account binding differs")
    result["basis"] = "NATIVE_FLEX_STATEMENT_LABEL"
    return result


def _finality_matrixport(ctx: _FinalityContext) -> dict[str, Any]:
    """Matrixport: the selected run's extraction summary."""

    content, manifest, catalog, root, end, result, evidence = (
        ctx.content,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.end,
        ctx.result,
        ctx.evidence,
    )
    run_id = _run_id(catalog.get("source_run_id"), "matrixport source run")
    run_root = root / "output" / run_id
    if (
        _bound_source_bytes(
            manifest,
            "reports/extraction_summary.json",
            run_root / "reports/extraction_summary.json",
        )
        != content
    ):
        raise ProviderLedgerError(
            "matrixport finality capture differs from selected run"
        )
    captured = datetime.fromtimestamp(
        int(evidence["run_end_ms"]) / 1000, tz=timezone.utc
    )
    if (
        evidence.get("status") != "COMPLETED"
        or evidence.get("run_id") != run_id
        or end >= captured.date()
    ):
        raise ProviderLedgerError(
            "matrixport finality does not support prior UTC daily label"
        )
    nav_bytes = _bound_source_bytes(
        manifest, "csv/nav_daily.csv", run_root / "csv/nav_daily.csv"
    )
    labels = set()
    for row in csv.DictReader(io.StringIO(nav_bytes.decode("utf-8-sig"))):
        timestamp = datetime.fromtimestamp(
            int(row["day_timestamp_ms"]) / 1000, tz=timezone.utc
        )
        if timestamp.isoformat().replace("+00:00", "Z") != row[
            "day_timestamp_utc"
        ].replace("+00:00", "Z"):
            raise ProviderLedgerError("matrixport native UTC label differs")
        labels.add(timestamp.date())
    if end not in labels:
        raise ProviderLedgerError("matrixport selected finality daily label is absent")
    result.update(
        basis="PRIOR_UTC_DAILY_LABEL_SELECTION",
        native_timezone="UTC",
        native_calendar="ALWAYS_ON",
    )
    # run_end_ms freezes the request boundary; it is not capture finish time.
    return result


def _finality_quantbase(ctx: _FinalityContext) -> dict[str, Any]:
    """Quantbase: the conversion-receipt policy label."""

    path, manifest, catalog, root, end, result, evidence = (
        ctx.path,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.end,
        ctx.result,
        ctx.evidence,
    )
    run_id = _run_id(
        _object(catalog.get("legacy_lineage"), "quantbase lineage")["run_id"],
        "quantbase run",
    )
    datasets = _objects(catalog.get("datasets"), "quantbase datasets")
    observed_paths = {str(r["relative_path"]) for r in datasets}
    refreshed = _strings(
        evidence.get("refreshed_datasets"), "quantbase refreshed datasets"
    )
    preserved = _strings(
        evidence.get("preserved_companions"), "quantbase preserved datasets"
    )
    if (
        len(set((*refreshed, *preserved))) != len(refreshed) + len(preserved)
        or {"csv/" + name for name in (*refreshed, *preserved)} != observed_paths
    ):
        raise ProviderLedgerError(
            "quantbase finality inventory differs from selected datasets"
        )
    # The conversion receipt's outputs must be the exact files selected by
    # the generation. Its literal cutoff is disclosed policy, never native
    # timezone or a provider finality guarantee.
    for item in datasets:
        relative = _relative(item["relative_path"], "quantbase dataset")
        artifact_id = "source/" + relative.as_posix()
        selected_bytes = _bound_source_bytes(
            manifest,
            artifact_id,
            root / "source-runs" / run_id / "artifacts" / relative,
        )
        original_bytes = _bound_source_bytes(
            manifest, artifact_id, path.parent / "artifacts" / relative
        )
        if (
            selected_bytes != original_bytes
            or hashlib.sha256(selected_bytes).hexdigest() != item["sha256"]
            or len(selected_bytes) != item["bytes"]
        ):
            raise ProviderLedgerError("quantbase finality dataset binding differs")
    daily = _bound_source_bytes(
        manifest,
        f"source/{_QUANTBASE_PRICEHISTORY}",
        path.parent / "artifacts" / _QUANTBASE_PRICEHISTORY,
    )
    labels = {
        _quantbase_day(r["time"], "Quantbase native label")
        for r in csv.DictReader(io.StringIO(daily.decode("utf-8-sig")))
    }
    intraday = {
        _day(d, "quantbase intraday label")
        for d in _strings(
            evidence.get("intraday_unfinalized_dates"), "quantbase intraday dates"
        )
    }
    # An empty intraday set is the next-trading-day capture: the file ends at the
    # cutoff label itself. It is accepted only then, because `max(labels - intraday)
    # == end` with nothing removed also proves no label lies past the cutoff.
    if (
        not labels
        or not intraday.issubset(labels)
        or (intraday and min(intraday) <= end)
        or not labels - intraday
        or max(labels - intraday) != end
        or evidence.get("latest_complete_daily_cutoff") != end.isoformat()
    ):
        raise ProviderLedgerError(
            "quantbase finality selection differs from actual daily labels"
        )
    if not intraday:
        # Nothing later than the cutoff label vouches for the cutoff bar, so the
        # capture itself must postdate the cutoff day: the hash-bound catalog's
        # holdings capture time, never a self-declared date.
        if _quantbase_snapshot_day(catalog) <= end:
            raise ProviderLedgerError(
                "quantbase finality without an unfinalized label needs a capture "
                "after the cutoff day"
            )
        result["basis"] = "NEXT_DAY_CAPTURE_NO_UNFINALIZED_LABEL"
        return result
    result["basis"] = "CONVERSION_RECEIPT_POLICY_SELECTED_NATIVE_LABEL"
    return result


_SCHWAB_DERIVED_PATCH_KEYS: Final = frozenset(
    {
        "schema",
        "derivation_basis",
        "patched_dates",
        "official_closes_manifest",
        "derivation_record",
        "replay",
        "patches",
    }
)
_SCHWAB_REPLAY_KEYS: Final = frozenset(
    {"positions_capture", "closes", "cash_security_type", "rounding"}
)
_SCHWAB_REPLAY_ROUNDING: Final = (
    "SUM_QUANTITY_X_CLOSE_QUANTIZE_0.01_HALF_EVEN_PLUS_CASH"
)
_SCHWAB_DERIVED_PATCH_ENTRY_KEYS: Final = frozenset(
    {
        "account_id",
        "native_sha256",
        "original_normalized_sha256",
        "patched_sha256",
        "original_values",
        "patched_values",
    }
)


def _schwab_pinned_bytes(value: object, name: str) -> bytes:
    ref = _object(value, name)
    if set(ref) != {"path", "sha256", "size_bytes"}:
        raise ProviderLedgerError(f"{name} binding differs")
    content, _, size = _verified_evidence_bytes(
        _absolute_regular_path(ref["path"], name), ref["sha256"], name
    )
    if size != ref["size_bytes"]:
        raise ProviderLedgerError(f"{name} size differs")
    return content


def _replay_schwab_patched_navs(
    patch: Mapping[str, Any],
    entries: Mapping[str, Mapping[str, Any]],
    catalog: Mapping[str, Any],
) -> dict[str, tuple[dict[str, Decimal], Decimal]]:
    """Recompute every patched NAV from pinned inputs; no tolerance, exact match.

    Returns the pinned holdings (quantity by symbol and cash, by account) it replayed from.

    Value = round(sum(quantity x official close), 2) + cash rows, from the
    hash-pinned all-brokerage holdings capture and hash-pinned official-close
    files. Independent of the normalizer that built the generation.
    """

    replay = _object(patch["replay"], "Schwab replay")
    if (
        not _SCHWAB_REPLAY_KEYS <= set(replay) <= _SCHWAB_REPLAY_KEYS | {"transactions"}
        or replay["rounding"] != _SCHWAB_REPLAY_ROUNDING
        or replay["cash_security_type"] != 9
    ):
        raise ProviderLedgerError("schwab derived patch replay declaration differs")
    closes: dict[tuple[str, date], Decimal] = {}
    seen_symbols: set[str] = set()
    for item in _objects(replay["closes"], "Schwab replay closes"):
        symbol = _text(item.get("symbol"), "Schwab replay close symbol")
        if symbol in seen_symbols:
            raise ProviderLedgerError("schwab replay close symbol repeats")
        seen_symbols.add(symbol)
        body = _schwab_pinned_bytes(
            {k: item.get(k) for k in ("path", "sha256", "size_bytes")},
            "replay close file",
        )
        for row in csv.DictReader(io.StringIO(body.decode("utf-8-sig"))):
            closes[(symbol, _day(row["date"], "Schwab replay close date"))] = _decimal(
                row["close"], "Schwab replay close"
            )
    capture = _object(
        json.loads(_schwab_pinned_bytes(replay["positions_capture"], "replay capture")),
        "Schwab replay capture",
    )
    suffix_account = {
        _text(e.get("native_suffix"), "Schwab suffix"): _text(
            e.get("account_id"), "Schwab crosswalk account"
        )
        for e in _objects(
            _object(
                catalog.get("journal_counterparty_crosswalk"), "Schwab crosswalk"
            ).get("entries"),
            "Schwab crosswalk entries",
        )
    }
    held: dict[str, tuple[dict[str, Decimal], Decimal]] = {}
    for account in _objects(capture.get("accounts"), "Schwab replay accounts"):
        account_id = suffix_account.get(
            _text(account.get("accountId"), "native id")[-3:]
        )
        if account_id is None or account_id in held:
            raise ProviderLedgerError("schwab replay capture account scope differs")
        quantities: dict[str, Decimal] = {}
        cash = Decimal(0)
        for group in _objects(account.get("groupedPositions"), "Schwab groups"):
            for row in _objects(group.get("holdingsRows"), "Schwab holdings rows"):
                if group.get("securityType") == replay["cash_security_type"]:
                    cash += _decimal(
                        _object(row["marketValue"], "Schwab market value")["val"],
                        "Schwab cash",
                    )
                else:
                    # the frozen holdings reader prefers dataSymbol over the nested symbol
                    listed = row.get("dataSymbol")
                    symbol = _text(
                        listed
                        if isinstance(listed, str) and listed.strip()
                        else _object(row["symbol"], "Schwab symbol")["symbol"],
                        "symbol",
                    )
                    quantities[symbol] = quantities.get(symbol, Decimal(0)) + _decimal(
                        _object(row["qty"], "Schwab quantity")["qty"], "Schwab qty"
                    )
        held[account_id] = (quantities, cash)
    record = _object(
        json.loads(
            _schwab_pinned_bytes(patch["derivation_record"], "derivation record")
        ),
        "Schwab derivation record",
    )
    # The transaction files of the derivation are bound by hash (altering or dropping one after
    # the declaration is a mismatch here). The holdings an account was priced from are the
    # capture's, rolled back to the day by the same function the derivation used.
    import schwab_rollback

    (end,) = [
        _day(d, "Schwab patched date")
        for d in _strings(patch["patched_dates"], "dates")
    ]
    rows_of: dict[str, list[dict[str, Any]]] = {}
    for pin in _objects(replay.get("transactions", []), "Schwab replay transactions"):
        pinned = _text(pin.get("account_id"), "Schwab replay transactions account")
        if pinned in rows_of or pinned not in held:
            raise ProviderLedgerError("schwab replay transactions scope differs")
        rows_of[pinned] = _objects(
            json.loads(
                _schwab_pinned_bytes(
                    {k: pin.get(k) for k in ("path", "sha256", "size_bytes")},
                    "replay transactions",
                )
            ),
            "Schwab replay transaction rows",
        )
    if not {
        a
        for a, r in record.items()
        if isinstance(r, dict) and r.get("rolled_back_rows")
    } <= set(rows_of):
        raise ProviderLedgerError("schwab replay transactions differ from the record")
    for account_id, rows in rows_of.items():
        try:
            stated_reading = _object(record.get(account_id, {}), "derivation row").get(
                "straddler_reading"
            )
            rolled = schwab_rollback.roll_back(
                account_id,
                rows,
                *held[account_id],
                end,
                {
                    None: schwab_rollback.STRADDLERS_REFUSED,
                    "IN_D": schwab_rollback.STRADDLERS_IN_D,
                    "OUT_D": schwab_rollback.STRADDLERS_OUT_D,
                }[stated_reading],
            )
        except schwab_rollback.RollbackError as exc:
            raise ProviderLedgerError(
                f"schwab replay roll-back refused: {exc}"
            ) from exc
        held[account_id] = (rolled.quantities, rolled.cash)
    for entry in entries.values():
        quantities, cash = held.get(entry["account_id"], ({}, Decimal(0)))
        if entry["account_id"] not in held:
            raise ProviderLedgerError("schwab replay account lacks holdings")
        for day_text, value in _object(entry["patched_values"], "values").items():
            day = _day(day_text, "Schwab patched row date")
            try:
                total = sum(
                    (q * closes[(sym, day)] for sym, q in quantities.items()),
                    Decimal(0),
                )
            except KeyError as exc:
                raise ProviderLedgerError(
                    "schwab replay lacks an official close"
                ) from exc
            replayed = total.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN) + cash
            stated = _object(record.get(entry["account_id"]), "derivation row")
            if replayed != _decimal(
                value, "Schwab patched value"
            ) or replayed != _decimal(
                stated.get(f"official_{day:%m%d}"), "derivation record value"
            ):
                raise ProviderLedgerError("schwab derived patch replay differs")
    return held


def _schwab_derived_patch(
    evidence: Mapping[str, Any], end: date, catalog: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """Declared patch set over a captured native NAV history, by native hash.

    The capture receipt stays the sole authority for what the provider
    returned. A patch is a disclosed DERIVATION (selected value = quantity x
    official close + cash) that replaces named native rows; it is never a
    provider finality claim. Each entry pins the original capture, the
    original normalized hash, the patched selected hash and both values.
    """

    raw = evidence.get("derived_patch")
    if raw is None:
        return {}
    patch = _object(raw, "Schwab derived patch")
    if (
        set(patch) != _SCHWAB_DERIVED_PATCH_KEYS
        or patch["schema"] != "schwab-nav-derived-patch/1"
        or patch["derivation_basis"] != "DERIVED_FROM_OFFICIAL_CLOSES"
    ):
        raise ProviderLedgerError("schwab derived patch declaration differs")
    dates = {
        _day(d, "Schwab patched date")
        for d in _strings(patch["patched_dates"], "Schwab patched dates")
    }
    if not dates or max(dates) > end:
        raise ProviderLedgerError("schwab derived patch dates differ")
    for key in ("official_closes_manifest", "derivation_record"):
        ref = _object(patch[key], f"derived patch {key}")
        if set(ref) != {"path", "sha256", "size_bytes"}:
            raise ProviderLedgerError(f"derived patch {key} binding differs")
        _, _, size = _verified_evidence_bytes(
            _absolute_regular_path(ref["path"], f"derived patch {key}"),
            ref["sha256"],
            f"derived patch {key}",
        )
        if size != ref["size_bytes"]:
            raise ProviderLedgerError(f"derived patch {key} size differs")
    entries: dict[str, dict[str, Any]] = {}
    for entry in _objects(patch["patches"], "Schwab derived patches"):
        if set(entry) != _SCHWAB_DERIVED_PATCH_ENTRY_KEYS:
            raise ProviderLedgerError("schwab derived patch entry differs")
        original = _object(entry["original_values"], "Schwab original values")
        patched = _object(entry["patched_values"], "Schwab patched values")
        if (
            not patched
            or set(original) != set(patched)
            or not {_day(d, "Schwab patched row date") for d in patched} <= dates
            or entry["native_sha256"] in entries
        ):
            raise ProviderLedgerError("schwab derived patch rows differ")
        entries[entry["native_sha256"]] = entry
    if not entries:
        raise ProviderLedgerError("schwab derived patch lists no accounts")
    _replay_schwab_patched_navs(patch, entries, catalog)
    return entries


def _check_schwab_patched_rows(
    patch: Mapping[str, Any],
    native: Mapping[date, Decimal],
    selected: Mapping[date, Decimal],
    capture: Mapping[str, Any],
) -> None:
    """Every patched row is declared; every other row equals the native capture."""

    patched = {
        _day(d, "Schwab patched row date"): _decimal(v, "Schwab patched value")
        for d, v in _object(patch["patched_values"], "Schwab patched values").items()
    }
    original = {
        _day(d, "Schwab original row date"): _decimal(v, "Schwab original value")
        for d, v in _object(patch["original_values"], "Schwab original values").items()
    }
    captured = datetime.fromisoformat(
        _utc_timestamp(capture["captured_at_utc"], "Schwab NAV capture").replace(
            "Z", "+00:00"
        )
    )
    new_york = ZoneInfo("America/New_York")
    if not set(native) <= set(selected) or any(
        day not in native
        or native[day] != original[day]
        or selected[day] != patched[day]
        or selected[day] == native[day]
        or captured < datetime(day.year, day.month, day.day, 16, tzinfo=new_york)
        for day in patched
    ):
        raise ProviderLedgerError("schwab derived patch rows differ from selected")
    if any(selected[d] != native[d] for d in native if d not in patched):
        raise ProviderLedgerError("schwab derived patch changes undeclared rows")


def _finality_schwab(ctx: _FinalityContext) -> dict[str, Any]:
    """Schwab: the recovered native NAV capture binding."""

    manifest, catalog, end, result, evidence = (
        ctx.manifest,
        ctx.catalog,
        ctx.end,
        ctx.result,
        ctx.evidence,
    )
    historical = {
        a.artifact_id: a
        for a in manifest.artifacts
        if a.schema_name == "schwab-wch-historical-balance"
    }
    if not historical:
        raise ProviderLedgerError(
            "schwab finality lacks selected historical NAV sources"
        )
    if "receipt_path" in evidence:
        # Existing recovered native NAV binding proof. Recheck its original
        # receipt and histories; the proof's PASS string is not authority.
        receipt_path = _absolute_regular_path(
            evidence["receipt_path"], "Schwab NAV capture receipt"
        )
        receipt_bytes, _, receipt_size = _verified_evidence_bytes(
            receipt_path, evidence["receipt_sha256"], "Schwab NAV capture receipt"
        )
        if receipt_size != evidence["receipt_size_bytes"]:
            raise ProviderLedgerError("schwab capture receipt size differs")
        captures = _objects(json.loads(receipt_bytes), "Schwab NAV captures")
        checks = _objects(evidence.get("checks"), "Schwab native binding checks")
        patches = _schwab_derived_patch(evidence, end, catalog)
        used_patches: set[str] = set()
        used: set[str] = set()
        times = []
        for capture in captures:
            matches = [c for c in checks if c["native_sha256"] == capture["nav_sha256"]]
            if capture.get("http_status") != 200 or len(matches) != 1:
                raise ProviderLedgerError("schwab native capture binding differs")
            patch = patches.get(capture["nav_sha256"])
            expected_sha = matches[0]["normalized_sha256"]
            if patch is not None:
                # The original capture binding must still hold byte for byte;
                # only then is the declared patched artifact admissible.
                if patch["original_normalized_sha256"] != expected_sha:
                    raise ProviderLedgerError(
                        "schwab derived patch original binding differs"
                    )
                used_patches.add(capture["nav_sha256"])
                expected_sha = patch["patched_sha256"]
            artifacts = [a for a in historical.values() if a.sha256 == expected_sha]
            if len(artifacts) != 1 or artifacts[0].artifact_id in used:
                raise ProviderLedgerError(
                    "schwab capture selected account scope differs"
                )
            artifact_id = artifacts[0].artifact_id
            used.add(artifact_id)
            native_path = receipt_path.parent / (
                _run_id(capture["alias"], "capture alias") + "-nav.json"
            )
            native_payload, _, _ = _verified_json(
                _absolute_regular_path(str(native_path), "Schwab native NAV"),
                capture["nav_sha256"],
                "Schwab native NAV",
            )
            values = {
                _quantbase_day(day, "Schwab native date"): _decimal(
                    value["AccountValue"], "Schwab native NAV"
                )
                for day, value in _object(
                    native_payload.get("histories"), "Schwab histories"
                ).items()
            }
            selected_values = _schwab_finality_values(
                catalog, artifact_id, None if patch is None else patch["account_id"]
            )
            if patch is not None:
                _check_schwab_patched_rows(patch, values, selected_values, capture)
                values = {day: selected_values[day] for day in values}
            if (
                not values
                or len(values) != capture["date_count"]
                or any(
                    selected_values.get(day) != value for day, value in values.items()
                )
                or end not in values
                or max(values) != end
            ):
                raise ProviderLedgerError(
                    "schwab native-to-selected NAV values or labels differ"
                )
            times.append(
                _utc_timestamp(capture["captured_at_utc"], "Schwab NAV capture")
            )
        if (
            used != set(historical)
            or len(checks) != len(captures)
            or used_patches != set(patches)
        ):
            raise ProviderLedgerError("schwab native capture inventory differs")
        result.update(
            capture_start_utc=min(times),
            capture_end_utc=max(times),
            basis="CAPTURED_NATIVE_HISTORICAL_NAV_LABEL_WITH_DECLARED_DERIVED_PATCH"
            if patches
            else "CAPTURED_NATIVE_HISTORICAL_NAV_LABEL",
        )
        return result
    roots = _object(evidence.get("roots"), "Schwab source roots")
    source_patch = _schwab_source_derived_patch(evidence, end, catalog)
    sources = [
        r
        for r in _objects(evidence.get("sources"), "Schwab sources")
        if r.get("role") == "WCH_NAV_CSV"
    ]
    if {r.get("artifact_id") for r in sources} != set(historical) or len(
        sources
    ) != len(historical):
        raise ProviderLedgerError("schwab source finality inventory differs")
    account_ids = {
        r["account_id"] for r in _objects(catalog.get("accounts"), "Schwab accounts")
    }
    if {r.get("account_id") for r in sources} != account_ids:
        raise ProviderLedgerError("schwab source finality account scope differs")
    for source in sources:
        artifact_id = source["artifact_id"]
        artifact = historical[artifact_id]
        if (
            source.get("expected_sha256") != artifact.sha256
            or source.get("expected_size_bytes") != artifact.size_bytes
        ):
            raise ProviderLedgerError("schwab source finality artifact differs")
        source_path = _absolute_path(
            roots[source["root_id"]], "Schwab source root"
        ) / _relative(source["relative_path"], "Schwab source path")
        nav_bytes = _bound_source_bytes(manifest, artifact_id, source_path)
        values = {
            _day(r["date"], "Schwab historical label"): _decimal(
                r["account_value"], "Schwab historical NAV"
            )
            for r in csv.DictReader(io.StringIO(nav_bytes.decode("utf-8-sig")))
        }
        if (
            values
            != _schwab_finality_values(catalog, artifact_id, source["account_id"])
            or end not in values
            or max(values) != end
        ):
            raise ProviderLedgerError("schwab source finality labels or values differ")
        _check_schwab_source_cutoff_row(source_patch, source["account_id"], values, end)
    if set(source_patch.entries) != source_patch.used:
        raise ProviderLedgerError("schwab source derived patch inventory differs")
    result["basis"] = (
        "SELECTED_HISTORICAL_NAV_LABEL_WITH_DECLARED_DERIVED_PATCH"
        if source_patch.entries
        else "SELECTED_HISTORICAL_NAV_LABEL_CAPTURE_TIME_UNKNOWN"
    )
    return result


_SCHWAB_SOURCE_PATCH_KEYS: Final = frozenset(
    {
        "schema",
        "derivation_basis",
        "patched_dates",
        "derivation_record",
        "replay",
        "native_balances",
        "patches",
    }
)
_SCHWAB_SOURCE_PATCH_ENTRY_KEYS: Final = frozenset(
    {"account_id", "original_values", "patched_values"}
)


class _SchwabSourcePatch(NamedTuple):
    """The cutoff-day NAV derivation a source-branch finality declares (empty when none is)."""

    entries: Mapping[str, Mapping[str, Any]]
    natives: Mapping[str, Mapping[date, Decimal]]
    flat_cash: Mapping[
        str, Decimal
    ]  # account to cash, for accounts the pinned holdings show flat
    used: set[str]


def _schwab_source_derived_patch(
    evidence: Mapping[str, Any], end: date, catalog: Mapping[str, Any]
) -> _SchwabSourcePatch:
    """The declared derived cutoff-day NAV rows of a source-branch finality, replayed exactly.

    A native ``balances.historical`` row for the cutoff day can be a stale carry of the day before.
    The declaration names each account whose selected cutoff row is a DERIVATION (quantity x official
    close + cash, replayed by ``_replay_schwab_patched_navs`` from pinned bytes with no tolerance),
    pins the native balances it replaces, and pins the derivation record.
    """

    raw = evidence.get("derived_patch")
    if raw is None:
        return _SchwabSourcePatch({}, {}, {}, set())
    patch = _object(raw, "Schwab source derived patch")
    if (
        set(patch) != _SCHWAB_SOURCE_PATCH_KEYS
        or patch["schema"] != "schwab-nav-source-derived-patch/1"
        or patch["derivation_basis"] != "DERIVED_FROM_OFFICIAL_CLOSES"
        or [
            _day(d, "Schwab patched date")
            for d in _strings(patch["patched_dates"], "dates")
        ]
        != [end]
    ):
        raise ProviderLedgerError("schwab source derived patch declaration differs")
    entries: dict[str, Mapping[str, Any]] = {}
    for entry in _objects(patch["patches"], "Schwab source derived patches"):
        account = _text(entry.get("account_id"), "Schwab patched account")
        original = _object(entry.get("original_values"), "Schwab original values")
        patched = _object(entry.get("patched_values"), "Schwab patched values")
        if (
            set(entry) != _SCHWAB_SOURCE_PATCH_ENTRY_KEYS
            or account in entries
            or set(original) != {end.isoformat()}
            or set(patched) != {end.isoformat()}
        ):
            raise ProviderLedgerError("schwab source derived patch entry differs")
        entries[account] = entry
    held = _replay_schwab_patched_navs(patch, entries, catalog)
    flat_cash = {
        account: cash for account, (quantities, cash) in held.items() if not quantities
    }
    natives: dict[str, Mapping[date, Decimal]] = {}
    for pin in _objects(patch["native_balances"], "Schwab native balances"):
        account = _text(pin.get("account_id"), "Schwab native balance account")
        if account in natives:
            raise ProviderLedgerError("schwab native balance account repeats")
        payload = _object(
            json.loads(
                _schwab_pinned_bytes(
                    {k: pin.get(k) for k in ("path", "sha256", "size_bytes")},
                    "Schwab native balances",
                )
            ),
            "Schwab native balances",
        )
        natives[account] = {
            _quantbase_day(day, "Schwab native date"): _decimal(
                _object(value, "Schwab native row")["AccountValue"], "Schwab native NAV"
            )
            for day, value in _object(payload.get("histories"), "histories").items()
        }
    return _SchwabSourcePatch(entries, natives, flat_cash, set())


def _check_schwab_source_cutoff_row(
    patch: _SchwabSourcePatch,
    account_id: str,
    values: Mapping[date, Decimal],
    end: date,
) -> None:
    """The selected cutoff row is a declared derivation, or is not a carry of the day before.

    A cutoff row equal to the prior row is accepted only for an account the pinned holdings capture shows
    flat (no position rows) whose cash equals that row: its NAV is its cash, so the repeat is exact.
    Anything else is a stale carry that finality must not claim as the cutoff day's NAV, however a
    record describes it.
    """

    entry = patch.entries.get(account_id)
    if entry is not None:
        native = patch.natives.get(account_id)
        day = end.isoformat()
        original = _decimal(entry["original_values"][day], "Schwab original value")
        patched = _decimal(entry["patched_values"][day], "Schwab patched value")
        if (
            native is None
            or native.get(end) != original
            or values[end] != patched
            or values[end] == native[end]
            or any(values.get(d) != v for d, v in native.items() if d != end)
        ):
            raise ProviderLedgerError("schwab derived patch rows differ from selected")
        patch.used.add(account_id)
        return
    prior = max((d for d in values if d < end), default=None)
    if prior is None or values[end] != values[prior]:
        return
    if patch.flat_cash.get(account_id) != values[end]:
        raise ProviderLedgerError(
            "schwab source NAV repeats its prior day without a derived patch: "
            "a stale carry cannot be the cutoff day's NAV"
        )


_FINALITY_VALIDATORS: Final = {
    "alpaca": _FinalityValidator(_finality_finite, False),
    "fidelity": _FinalityValidator(_finality_finite, False),
    "ibkr": _FinalityValidator(_finality_ibkr, False),
    "matrixport": _FinalityValidator(_finality_matrixport, True),
    "portfolio123": _FinalityValidator(_finality_finite, False),
    "quantbase": _FinalityValidator(_finality_quantbase, True),
    "schwab": _FinalityValidator(_finality_schwab, True),
}


def _path_free_ref(ref: Mapping[str, Any]) -> dict[str, Any]:
    """A receipt names an evidence file by name, hash and size, never by the absolute
    path of the world it was built in: the receipt is a ledger artifact, so a path would
    move the ledger generation id between byte-identical worlds (#907)."""

    return {
        "path": Path(str(ref["path"])).name,
        "sha256": ref["sha256"],
        "size_bytes": ref["size_bytes"],
    }


def _validate_observed_finality_evidence(
    provider_id: str, selected: Mapping[str, Any]
) -> dict[str, Any]:
    """Derive selection evidence from the selected bytes, never a PASS bundle.

    Finalized-through is a policy-selected usable label, not a provider promise
    against restatement. Missing native timezone or capture time stays unknown.
    """
    ref = _object(selected["finality_evidence"], "finality evidence")
    if (
        set(ref) != {"path", "sha256", "size_bytes"}
        or type(ref["size_bytes"]) is not int
        or ref["size_bytes"] < 1
    ):
        raise ProviderLedgerError("finality evidence binding differs")
    path = _absolute_regular_path(ref["path"], "finality evidence")
    content, digest, size = _verified_evidence_bytes(
        path, ref["sha256"], "finality evidence"
    )
    if size != ref["size_bytes"]:
        raise ProviderLedgerError("finality evidence size differs")
    manifest, catalog, root = _selected_finality_sources(provider_id, selected)
    end = _day(selected["finalized_through"], "observation finality")
    if manifest.coverage.observed_end is None or end > manifest.coverage.observed_end:
        raise ProviderLedgerError("finality exceeds selected source boundary")
    result: dict[str, Any] = {
        "basis": "SELECTED_SOURCE_DATE_LABELS",
        "provider_finality_guarantee": False,
        "native_timezone": None,
        "native_calendar": None,
        "capture_start_utc": None,
        "capture_end_utc": None,
    }
    validator = _FINALITY_VALIDATORS.get(provider_id)
    evidence: Mapping[str, Any] = {}
    if validator is None or validator.json_evidence:
        try:
            parsed = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderLedgerError(
                "native finality evidence is invalid JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise ProviderLedgerError(
                "native finality evidence must be a source object"
            )
        evidence = parsed
    if validator is None:
        raise ProviderLedgerError("provider finality convention is unsupported")
    return validator.check(
        _FinalityContext(
            selected,
            path,
            content,
            digest,
            size,
            manifest,
            catalog,
            root,
            end,
            result,
            evidence,
        )
    )


def _observed_provider_selection(
    run_observation: Mapping[str, Any],
    provider_id: str,
    reference: Mapping[str, Any],
    baseline_as_of: date,
) -> Mapping[str, Any]:
    """Return one hash-bound staged selection without consulting CURRENT."""

    if (
        _day(run_observation.get("financial_cutoff"), "run observation cutoff")
        != baseline_as_of
    ):
        raise ProviderLedgerError("run observation cutoff differs from ledger")
    selected = _object(
        _object(run_observation.get("providers"), "run observation providers").get(
            provider_id
        ),
        f"{provider_id} run observation",
    )
    if set(selected) != {
        "root",
        "generation_id",
        "manifest_sha256",
        "catalog_sha256",
        "qualification",
        "generation_as_of_date",
        "finalized_through",
        "finality_evidence",
    }:
        raise ProviderLedgerError(
            f"{provider_id} run observation selection keys differ"
        )
    selection_keys = (
        "root",
        "generation_id",
        "manifest_sha256",
        "catalog_sha256",
        "qualification",
    )
    if {key: selected.get(key) for key in selection_keys} != {
        key: reference.get(key) for key in selection_keys
    }:
        raise ProviderLedgerError(f"{provider_id} run observation selection differs")
    _validate_observed_finality_evidence(provider_id, selected)
    return selected


def _provider(
    provider_id: str,
    value: object,
    baseline_as_of: date,
    *,
    run_observation: Mapping[str, Any] | None = None,
) -> tuple[
    ProviderGenerationIdentity,
    GenerationManifest,
    dict[str, Any],
    tuple[SourceArtifact, SourceArtifact],
    Path,
]:
    ref = _object(value, f"providers.{provider_id}")
    expected = {
        "catalog_sha256",
        "generation_id",
        "manifest_sha256",
        "qualification",
        "root",
    }
    if set(ref) != expected:
        raise ProviderLedgerError(f"{provider_id} provider reference keys differ")
    root = Path(_text(ref["root"], f"{provider_id}.root")).resolve()
    generation_id = _run_id(ref["generation_id"], f"{provider_id}.generation_id")
    generation_root = root / "generations" / generation_id
    manifest_path = _exact_file(
        generation_root, Path("generation.json"), f"{provider_id} manifest"
    )
    catalog_name, versions = _PROVIDER_CATALOGS[provider_id]
    catalog_path = _exact_file(
        generation_root, Path(catalog_name), f"{provider_id} catalog"
    )
    manifest, manifest_hash, manifest_size = _manifest(
        manifest_path, ref["manifest_sha256"], f"{provider_id} manifest"
    )
    if manifest.generation_id != generation_id or (
        run_observation is None and manifest.as_of_date > baseline_as_of
    ):
        raise ProviderLedgerError(f"{provider_id} generation identity or date differs")
    catalog, catalog_hash, catalog_size = _verified_json(
        catalog_path, ref["catalog_sha256"], f"{provider_id} catalog"
    )
    if not any(
        artifact.sha256 == catalog_hash and artifact.size_bytes == catalog_size
        for artifact in manifest.artifacts
    ):
        raise ProviderLedgerError(
            f"{provider_id} catalog is not an artifact of its generation manifest"
        )
    schema_version = catalog.get("catalog_schema_version")
    if schema_version not in versions:
        raise ProviderLedgerError(f"{provider_id} catalog schema is unsupported")
    try:
        qualification = GenerationQualification(
            _text(ref["qualification"], f"{provider_id}.qualification")
        )
    except ValueError as exc:
        raise ProviderLedgerError(
            f"{provider_id} qualification is unsupported"
        ) from exc
    selection = (
        _observed_provider_selection(run_observation, provider_id, ref, baseline_as_of)
        if run_observation is not None
        else None
    )
    if selection is not None and (
        _day(
            selection.get("generation_as_of_date"),
            f"{provider_id} observation generation date",
        )
        != manifest.as_of_date
        or manifest.coverage.observed_end is None
        or _day(
            selection.get("finalized_through"),
            f"{provider_id} observation finality",
        )
        > manifest.coverage.observed_end
    ):
        raise ProviderLedgerError(
            f"{provider_id} observed finality or generation differs"
        )
    if qualification is GenerationQualification.STAGED_COMPLETE:
        if selection is None:
            raise ProviderLedgerError(
                f"{provider_id} staged qualification requires a run observation"
            )
        if (
            manifest.coverage.status
            is not CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
        ):
            raise ProviderLedgerError(
                f"{provider_id} staged finality or coverage differs"
            )
    elif qualification is GenerationQualification.PUBLISHED_COMPLETE:
        current_path = root / "CURRENT.json"
        if not current_path.is_file() or current_path.is_symlink():
            raise ProviderLedgerError(f"{provider_id} published pointer is missing")
        try:
            current = CurrentPointer.from_json_bytes(current_path.read_bytes())
        except Exception as exc:
            raise ProviderLedgerError(
                f"{provider_id} published pointer is invalid"
            ) from exc
        if current.generation_id != generation_id:
            raise ProviderLedgerError(f"{provider_id} generation is not current")
        if (
            manifest.coverage.status
            is not CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
        ):
            raise ProviderLedgerError(
                f"{provider_id} complete qualification contradicts coverage"
            )
    elif qualification is GenerationQualification.ACCEPTED_PARTIAL:
        if manifest.coverage.status is not CoverageStatus.PARTIAL:
            raise ProviderLedgerError(
                f"{provider_id} partial qualification contradicts coverage"
            )
    elif provider_id != "fidelity":
        raise ProviderLedgerError(
            "FINITE_STATIC qualification is reserved for Fidelity"
        )
    identity = ProviderGenerationIdentity(
        provider_id=provider_id,
        generation_id=generation_id,
        manifest_sha256=_text(ref["manifest_sha256"], "manifest_sha256"),
        catalog_sha256=catalog_hash,
        qualification=qualification,
    )
    artifacts = (
        SourceArtifact(
            artifact_id=f"providers/{provider_id}/generation.json",
            sha256=manifest_hash,
            size_bytes=manifest_size,
            as_of_date=manifest.as_of_date,
            schema_name="generation-manifest",
            schema_version="1",
        ),
        SourceArtifact(
            artifact_id=f"providers/{provider_id}/{catalog_name}",
            sha256=catalog_hash,
            size_bytes=catalog_size,
            as_of_date=manifest.as_of_date,
            schema_name=f"{provider_id}-generation-catalog",
            schema_version=str(schema_version),
        ),
    )
    return identity, manifest, catalog, artifacts, root


def _contract_fx_segment(financial_contract: Mapping[str, Any]) -> dict[str, Any]:
    segments = [
        row
        for row in _objects(
            financial_contract.get("source_segments"), "financial MVP source_segments"
        )
        if row.get("source_id") == "portfolio-fx-rates"
    ]
    if len(segments) != 1:
        raise ProviderLedgerError("portfolio FX contract segment is absent")
    return segments[0]


_ZERO_FINANCING_KEYS: Final = frozenset(
    {
        "mapping_path",
        "mapping_sha256",
        "provider_id",
        "statements_dir",
        "sums_path",
        "sums_sha256",
    }
)


def _pinned_file(path_value: object, sha256: object, name: str) -> bytes:
    path = _absolute_regular_path(path_value, name)
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ProviderLedgerError(f"{name} identity differs")
    return raw


def _zero_financing_rows(
    value: object,
    accounts: set[str],
    providers: set[str],
    as_of: date,
    history_start: Mapping[str, date] | None = None,
) -> tuple[str, list[dict[str, Any]], list[SourceArtifact]]:
    """Provider-observed zero-financing days, derived HERE from the retained statements.

    The spec pins the statement directory's SHA256SUMS, the local-only account mapping and
    names the provider; the ledger re-hashes every statement from disk and runs the reader
    itself (``zero_financing_statements.build``), so no hand-written artifact can enter and
    each row's statement hash and page come from bytes the ledger verified.  Returns the
    provider, the rows (account-level observations: no strategy, dated, pinned) and the
    source artifacts to record in the generation manifest."""

    ref = _object(value, "zero_financing_observations")
    capture_keys = {"captures_dir", "captures_sums_path", "captures_sums_sha256"}
    driver_keys = {"driver_binding_path", "driver_binding_sha256"}
    if set(ref) & driver_keys not in (set(), driver_keys) or set(
        ref
    ) - driver_keys not in (
        _ZERO_FINANCING_KEYS,
        _ZERO_FINANCING_KEYS | capture_keys,
    ):
        raise ProviderLedgerError("zero_financing_observations keys differ")
    provider_id = _text(ref["provider_id"], "zero_financing_observations.provider_id")
    if provider_id not in providers:
        raise ProviderLedgerError(
            "zero_financing_observations names a provider the spec does not declare"
        )
    sums_raw = _pinned_file(ref["sums_path"], ref["sums_sha256"], "statement sums")
    mapping_raw = _pinned_file(
        ref["mapping_path"], ref["mapping_sha256"], "statement account mapping"
    )
    directory = _absolute_path(ref["statements_dir"], "statements_dir")
    if not directory.is_dir() or directory.is_symlink():
        raise ProviderLedgerError("zero_financing_observations statements_dir differs")
    captures: dict[str, bytes] = {}
    capture_names: dict[str, str] = {}
    capture_artifacts: list[SourceArtifact] = []
    capture_dir: Path | None = None
    capture_sums_raw: bytes | None = None
    mapping = None
    if "captures_dir" in ref:
        # the post-statement bracket: dated account captures, pinned by their own sums
        capture_dir = _absolute_path(ref["captures_dir"], "captures_dir")
        capture_sums_raw = _pinned_file(
            ref["captures_sums_path"], ref["captures_sums_sha256"], "capture sums"
        )
        try:
            mapping = zero_financing_statements.load_mapping(mapping_raw, provider_id)
            capture_sums = zero_financing_statements.load_sums(capture_sums_raw)
        except (ValueError, zero_financing_statements.ZeroFinancingError) as exc:
            raise ProviderLedgerError(f"zero_financing_observations: {exc}") from exc
        for name, digest in sorted(capture_sums.items()):
            path = capture_dir / name
            if not path.is_file() or path.is_symlink():
                raise ProviderLedgerError("a pinned capture file is missing")
            content = path.read_bytes()
            if hashlib.sha256(content).hexdigest() != digest:
                raise ProviderLedgerError("a pinned capture file identity differs")
            capture_artifacts.append(
                SourceArtifact(
                    artifact_id=f"zero-financing/{provider_id}/captures/{name}",
                    sha256=digest,
                    size_bytes=len(content),
                    as_of_date=as_of,
                    schema_name=f"{provider_id}-account-capture",
                    schema_version="1",
                )
            )
            prefix = f"{provider_id}-capture-"
            if name.startswith(prefix) and name.endswith(".json"):
                label = name[len(prefix) : -len(".json")]
                if label in mapping:
                    captures[mapping[label][0]] = content
                    capture_names[mapping[label][0]] = name
                # a capture of an account that is not mapped (a bank checking account that
                # has no ledger account) is pinned in the manifest and read by nothing
        capture_artifacts.append(
            SourceArtifact(
                artifact_id=f"zero-financing/{provider_id}/captures/SHA256SUMS",
                sha256=hashlib.sha256(capture_sums_raw).hexdigest(),
                size_bytes=len(capture_sums_raw),
                as_of_date=as_of,
                schema_name="capture-sums",
                schema_version="1",
            )
        )
    driver: dict[str, zero_financing_statements.DriverCash] = {}
    if "driver_binding_path" in ref:
        # the capture driver's ingest bundle: live cash and transactions of every account
        binding_raw = _pinned_file(
            ref["driver_binding_path"], ref["driver_binding_sha256"], "driver binding"
        )
        bundle = _absolute_path(ref["driver_binding_path"], "driver_binding_path")
        try:
            driver, read = zero_financing_statements.load_driver_bundle(
                binding_raw, bundle.parent
            )
        except (
            OSError,
            KeyError,
            ValueError,
            zero_financing_statements.ZeroFinancingError,
        ) as exc:
            raise ProviderLedgerError(f"zero_financing_observations: {exc}") from exc
        binding_sha = hashlib.sha256(binding_raw).hexdigest()
        capture_artifacts += [
            SourceArtifact(
                artifact_id=f"zero-financing/{provider_id}/driver/{name}",
                sha256=digest,
                size_bytes=size,
                as_of_date=as_of,
                schema_name=f"{provider_id}-driver-capture",
                schema_version="1",
            )
            for name, digest, size in [
                *read,
                ("ingest-binding.json", binding_sha, len(binding_raw)),
            ]
        ]
    try:
        artifact = zero_financing_statements.build(
            directory,
            zero_financing_statements.load_sums(sums_raw),
            mapping or zero_financing_statements.load_mapping(mapping_raw, provider_id),
            provider_id=provider_id,
            captures=captures or None,
            capture_dir=capture_dir,
            cutoff=as_of,
            history_start=history_start,
            capture_names=capture_names,
            driver=driver or None,
        )
        rows = zero_financing_statements.validate_rows(artifact, accounts)
    except (
        OSError,
        ValueError,
        zero_financing_statements.ZeroFinancingError,
    ) as exc:
        raise ProviderLedgerError(f"zero_financing_observations: {exc}") from exc
    artifacts = (
        [
            SourceArtifact(
                artifact_id=f"zero-financing/{provider_id}/{item['name']}",
                sha256=item["sha256"],
                size_bytes=item["size_bytes"],
                as_of_date=as_of,
                schema_name=f"{provider_id}-statement-pdf",
                schema_version="1",
            )
            for item in artifact["statement_manifest"]
        ]
        + capture_artifacts
        + [
            SourceArtifact(
                artifact_id=f"zero-financing/{provider_id}/SHA256SUMS",
                sha256=hashlib.sha256(sums_raw).hexdigest(),
                size_bytes=len(sums_raw),
                as_of_date=as_of,
                schema_name="statement-sums",
                schema_version="1",
            ),
            SourceArtifact(
                artifact_id=f"zero-financing/{provider_id}/account-mapping",
                sha256=hashlib.sha256(mapping_raw).hexdigest(),
                size_bytes=len(mapping_raw),
                as_of_date=as_of,
                schema_name="statement-account-mapping",
                schema_version="1",
            ),
        ]
    )
    extractor = zero_financing_statements.extractor_identity().encode("utf-8")
    artifacts.append(
        SourceArtifact(
            artifact_id=f"zero-financing/{provider_id}/extractor-identity",
            sha256=hashlib.sha256(extractor).hexdigest(),
            size_bytes=len(extractor),
            as_of_date=as_of,
            schema_name="statement-extractor-identity",
            schema_version="1",
        )
    )
    manifest_ids = {a.artifact_id for a in artifacts}
    for row in rows:
        if row["source_artifact_id"] not in manifest_ids:
            raise ProviderLedgerError(
                "zero_financing_observations: a row names a source the manifest lacks"
            )
    # every input that can change a row is part of the generation id
    identity = "\n".join(
        [
            hashlib.sha256(sums_raw).hexdigest(),
            hashlib.sha256(mapping_raw).hexdigest(),
            hashlib.sha256(capture_sums_raw or b"").hexdigest(),
            hashlib.sha256(extractor).hexdigest(),
            as_of.isoformat(),
        ]
    )
    generation = f"zero-financing-{hashlib.sha256(identity.encode()).hexdigest()[:24]}"
    out: list[dict[str, Any]] = []
    for row in rows:
        source_id = f"zero-financing:{row['account_id']}:{row['as_of_date']}"
        out.append(
            {
                **row,
                "evidence_layer": "ACCOUNT_LIVE",
                "generation_id": generation,
                "mapping_status": "UNMAPPED",
                "mapping_reason": "ACCOUNT_LEVEL_OBSERVATION",
                "record_id": f"{row['provider_id']}:{source_id}",
                "source_record_id": source_id,
                "strategy_id": None,
            }
        )
    return provider_id, out, artifacts


def _zero_financing_replay_rows(
    ref: Mapping[str, Any],
    providers: set[str],
    provider_facts: Mapping[str, Mapping[str, Any]],
    as_of: date,
    first_nav: Mapping[str, date],
) -> tuple[str, list[dict[str, Any]], list[SourceArtifact]]:
    """Zero-financing days DERIVED from a provider's pinned wallet ledger (F2).

    Every input is a pinned file the ledger re-hashes from disk; the reader
    (``zero_financing_replay.build``) refuses, with a named reason, anything that does not
    close.  The provider must have exactly one observed account; rows run from its first
    NAV day to the as-of date, so a day without a published NAV is still covered."""

    if set(ref) != {"provider_id", "files", "credit_response_sha256"}:
        raise ProviderLedgerError("zero_financing replay keys differ")
    provider_id = _text(ref["provider_id"], "zero_financing replay provider_id")
    if provider_id not in providers:
        raise ProviderLedgerError("zero_financing replay names an undeclared provider")
    pinned = _object(ref["files"], "zero_financing replay files")
    if set(pinned) != set(zero_financing_replay.FILES):
        raise ProviderLedgerError("zero_financing replay files differ")
    contents: dict[str, bytes] = {}
    artifacts: list[SourceArtifact] = []
    for name in zero_financing_replay.FILES:
        item = _object(pinned[name], f"zero_financing replay {name}")
        if set(item) != {"path", "sha256"}:
            raise ProviderLedgerError("zero_financing replay file keys differ")
        raw = _pinned_file(item["path"], item["sha256"], f"replay {name}")
        contents[name] = raw
        artifacts.append(
            SourceArtifact(
                artifact_id=f"zero-financing/{provider_id}/replay/{name}",
                sha256=hashlib.sha256(raw).hexdigest(),
                size_bytes=len(raw),
                as_of_date=as_of,
                schema_name=f"{provider_id}-wallet-replay-input",
                schema_version="1",
            )
        )
    observed = {
        str(row["account_id"])
        for row in provider_facts.get(provider_id, {}).get("nav_observations", [])
    }
    if len(observed) != 1:
        raise ProviderLedgerError(
            "zero_financing replay needs exactly one observed account"
        )
    account = next(iter(observed))
    try:
        artifact = zero_financing_replay.build(
            contents,
            provider_id=provider_id,
            account_id=account,
            first_day=first_nav[account],
            cutoff=as_of,
            credit_response_sha256=_text(
                ref["credit_response_sha256"], "credit_response_sha256"
            ),
        )
        rows = zero_financing_statements.validate_rows(artifact, {account})
    except (
        KeyError,
        ValueError,
        zero_financing_replay.ReplayError,
        zero_financing_statements.ZeroFinancingError,
    ) as exc:
        raise ProviderLedgerError(f"zero_financing replay: {exc}") from exc
    identity = "\n".join(
        [hashlib.sha256(contents[n]).hexdigest() for n in zero_financing_replay.FILES]
        + [str(ref["credit_response_sha256"]), as_of.isoformat()]
    )
    generation = f"zero-financing-{hashlib.sha256(identity.encode()).hexdigest()[:24]}"
    out = []
    for row in rows:
        source_id = f"zero-financing:{row['account_id']}:{row['as_of_date']}"
        out.append(
            {
                **row,
                "evidence_layer": "ACCOUNT_LIVE",
                "generation_id": generation,
                "mapping_status": "UNMAPPED",
                "mapping_reason": "ACCOUNT_LEVEL_OBSERVATION",
                "record_id": f"{provider_id}:{source_id}",
                "source_record_id": source_id,
                "strategy_id": None,
            }
        )
    return provider_id, out, artifacts


_GROSS_EXPOSURE_KEYS: Final = frozenset({"accounts", "closes", "provider_id"})
_ZERO_HOLDINGS_KEYS: Final = frozenset(
    {"account_id", "balances", "capture_date", "last3"}
)


def _schwab_gross_exposure_rows(
    value: object,
    providers: set[str],
    as_of: date,
    combined: Mapping[str, Sequence[Mapping[str, Any]]],
    zero_rows: Sequence[Mapping[str, Any]],
    manifests: Mapping[str, Any],
    empty_position_accounts: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], list[SourceArtifact]]:
    """Gross position value at the cutoff for the named accounts (#894 F2 part a).

    The spec names the provider, the accounts and the hash-pinned vendor close files; the
    rows come from ``schwab_leverage_observations`` (two closures, or a refusal row).  An
    optional ``zero_holdings`` list pins, per account that holds nothing, the live balances
    capture its zero gross is closed against."""

    ref = _object(value, "schwab_gross_exposure")
    if set(ref) not in (_GROSS_EXPOSURE_KEYS, _GROSS_EXPOSURE_KEYS | {"zero_holdings"}):
        raise ProviderLedgerError("schwab_gross_exposure keys differ")
    provider_id = _text(ref["provider_id"], "schwab_gross_exposure.provider_id")
    if provider_id not in providers or provider_id not in manifests:
        raise ProviderLedgerError(
            "schwab_gross_exposure names a provider the spec does not declare"
        )
    if not isinstance(ref["accounts"], list):
        raise ProviderLedgerError("schwab_gross_exposure accounts differ")
    accounts = [
        _text(item, "schwab_gross_exposure.accounts item") for item in ref["accounts"]
    ]
    observed = {
        str(r["account_id"])
        for r in combined.get("nav_observations", [])
        if r.get("provider_id") == provider_id
    }
    if not accounts or len(set(accounts)) != len(accounts) or set(accounts) - observed:
        raise ProviderLedgerError(
            "schwab_gross_exposure accounts differ from the provider's observed accounts"
        )
    closes: dict[tuple[str, str], Decimal] = {}
    close_source_index: dict[tuple[str, str], int] = {}
    artifacts: list[SourceArtifact] = []
    digests: list[str] = []
    for item in _objects(ref["closes"], "schwab_gross_exposure.closes"):
        file_ref = _object(item, "schwab_gross_exposure close file")
        if set(file_ref) != {"path", "sha256", "size_bytes"}:
            raise ProviderLedgerError("schwab_gross_exposure close file keys differ")
        raw = _pinned_file(file_ref["path"], file_ref["sha256"], "close file")
        if len(raw) != file_ref["size_bytes"]:
            raise ProviderLedgerError("close file size differs")
        try:
            for key, close in schwab_leverage_observations.load_closes(raw).items():
                if closes.setdefault(key, close) != close:
                    raise ProviderLedgerError("close files disagree on a close")
                close_source_index.setdefault(key, len(artifacts))
        except (
            UnicodeDecodeError,
            schwab_leverage_observations.SchwabExposureError,
        ) as exc:
            raise ProviderLedgerError(f"schwab_gross_exposure: {exc}") from exc
        digest = hashlib.sha256(raw).hexdigest()
        digests.append(digest)
        artifacts.append(
            SourceArtifact(
                artifact_id=f"gross-exposure/{provider_id}/closes-{digest[:16]}.csv",
                sha256=digest,
                size_bytes=len(raw),
                as_of_date=as_of,
                schema_name="vendor-daily-closes",
                schema_version="1",
            )
        )
    if not artifacts:
        raise ProviderLedgerError("schwab_gross_exposure names no close file")
    closes_sources = [
        {"artifact_id": a.artifact_id, "sha256": a.sha256} for a in artifacts
    ]
    zero_holdings: dict[str, dict[str, Any]] = {}
    if "zero_holdings" in ref:
        if not isinstance(ref["zero_holdings"], list):
            raise ProviderLedgerError("schwab_gross_exposure zero_holdings differ")
        for item in _objects(
            ref["zero_holdings"], "schwab_gross_exposure.zero_holdings"
        ):
            held = _object(item, "schwab_gross_exposure zero holding")
            if set(held) != _ZERO_HOLDINGS_KEYS:
                raise ProviderLedgerError(
                    "schwab_gross_exposure zero holding keys differ"
                )
            account = _text(held["account_id"], "zero holding account_id")
            if account not in accounts or account in zero_holdings:
                raise ProviderLedgerError(
                    "schwab_gross_exposure zero holding names an unlisted or repeated account"
                )
            file_ref = _object(held["balances"], "zero holding balances")
            if set(file_ref) != {"path", "sha256", "size_bytes"}:
                raise ProviderLedgerError("zero holding balances keys differ")
            raw = _pinned_file(file_ref["path"], file_ref["sha256"], "balances capture")
            if len(raw) != file_ref["size_bytes"]:
                raise ProviderLedgerError("balances capture size differs")
            try:
                balances = schwab_leverage_observations.load_balances(
                    raw, _text(held["last3"], "zero holding last3")
                )
                stamp = schwab_leverage_observations.capture_stamp(raw)
                capture_date = schwab_leverage_observations.check_capture_date(
                    _text(held["capture_date"], "zero holding capture_date"), stamp
                )
            except schwab_leverage_observations.SchwabExposureError as exc:
                raise ProviderLedgerError(f"schwab_gross_exposure: {exc}") from exc
            digest = hashlib.sha256(raw).hexdigest()
            digests.append(digest)
            artifact = SourceArtifact(
                artifact_id=f"gross-exposure/{provider_id}/balances-{digest[:16]}.json",
                sha256=digest,
                size_bytes=len(raw),
                as_of_date=as_of,
                schema_name="live-balances-capture",
                schema_version="1",
            )
            artifacts.append(artifact)
            zero_holdings[account] = {
                "balances": balances,
                "capture_date": capture_date,
                "capture_stamp": stamp,
                "source": {"artifact_id": artifact.artifact_id, "sha256": digest},
            }
    cutoff = as_of.isoformat()
    observation = (
        "gross-exposure-"
        + hashlib.sha256(
            "\n".join(
                [
                    *sorted(digests),
                    cutoff,
                    *sorted(accounts),
                    *(
                        f"{a}:{zero_holdings[a]['capture_date']}"
                        for a in sorted(zero_holdings)
                    ),
                ]
            ).encode()
        ).hexdigest()[:24]
    )
    rows = schwab_leverage_observations.gross_exposure_rows(
        accounts=accounts,
        positions=[
            r
            for r in combined.get("positions", [])
            if r.get("provider_id") == provider_id
        ],
        nav_rows=[
            r
            for r in combined.get("nav_observations", [])
            if r.get("provider_id") == provider_id
        ],
        zero_financing_rows=zero_rows,
        transactions=[
            r
            for r in combined.get("transactions", [])
            if r.get("provider_id") == provider_id
        ],
        closes=closes,
        closes_sources=closes_sources,
        close_source_index=close_source_index,
        empty_position_accounts=empty_position_accounts,
        zero_holdings=zero_holdings,
        cutoff=cutoff,
        provider_id=provider_id,
        generation_id=manifests[provider_id].generation_id,
    )
    return (
        [{**row, "observation_generation_id": observation} for row in rows],
        artifacts,
    )


_MARGIN_INTEREST_KEYS: Final = _ZERO_FINANCING_KEYS | {"accounts"}


def _schwab_margin_interest_rows(
    value: object,
    providers: set[str],
    as_of: date,
    combined: Mapping[str, Sequence[Mapping[str, Any]]],
    manifests: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[SourceArtifact]]:
    """Statement evidence of the named margin accounts' interest (#894 F2 part b).

    The spec pins the statement directory's SHA256SUMS and the local-only account mapping
    exactly as ``zero_financing_observations`` does; the ledger re-hashes every statement
    and reads the margin-interest tables, charged periods and interest-paid columns itself
    (``schwab_margin_interest``)."""

    ref = _object(value, "schwab_margin_interest")
    if set(ref) != _MARGIN_INTEREST_KEYS:
        raise ProviderLedgerError("schwab_margin_interest keys differ")
    provider_id = _text(ref["provider_id"], "schwab_margin_interest.provider_id")
    if provider_id not in providers or provider_id not in manifests:
        raise ProviderLedgerError(
            "schwab_margin_interest names a provider the spec does not declare"
        )
    if not isinstance(ref["accounts"], list):
        raise ProviderLedgerError("schwab_margin_interest accounts differ")
    accounts = {
        _text(item, "schwab_margin_interest.accounts item") for item in ref["accounts"]
    }
    observed = {
        str(r["account_id"])
        for r in combined.get("nav_observations", [])
        if r.get("provider_id") == provider_id
    }
    if not accounts or len(accounts) != len(ref["accounts"]) or accounts - observed:
        raise ProviderLedgerError(
            "schwab_margin_interest accounts differ from the provider's observed accounts"
        )
    sums_raw = _pinned_file(ref["sums_path"], ref["sums_sha256"], "statement sums")
    mapping_raw = _pinned_file(
        ref["mapping_path"], ref["mapping_sha256"], "statement account mapping"
    )
    directory = _absolute_path(ref["statements_dir"], "statements_dir")
    if not directory.is_dir() or directory.is_symlink():
        raise ProviderLedgerError("schwab_margin_interest statements_dir differs")
    prefix = f"margin-interest/{provider_id}"
    try:
        rows, manifest = schwab_margin_interest.statement_rows(
            directory,
            zero_financing_statements.load_sums(sums_raw),
            zero_financing_statements.load_mapping(mapping_raw, provider_id),
            provider_id=provider_id,
            accounts=accounts,
            prefix=prefix,
        )
    except (OSError, ValueError, zero_financing_statements.ZeroFinancingError) as exc:
        raise ProviderLedgerError(f"schwab_margin_interest: {exc}") from exc
    if not rows:
        raise ProviderLedgerError("schwab_margin_interest found no margin statement")
    artifacts = [
        SourceArtifact(
            artifact_id=f"{prefix}/{item['name']}",
            sha256=item["sha256"],
            size_bytes=item["size_bytes"],
            as_of_date=as_of,
            schema_name=f"{provider_id}-statement-pdf",
            schema_version="1",
        )
        for item in manifest
        if any(r["source_artifact_id"] == f"{prefix}/{item['name']}" for r in rows)
    ] + [
        SourceArtifact(
            artifact_id=f"{prefix}/SHA256SUMS",
            sha256=hashlib.sha256(sums_raw).hexdigest(),
            size_bytes=len(sums_raw),
            as_of_date=as_of,
            schema_name="statement-sums",
            schema_version="1",
        ),
        SourceArtifact(
            artifact_id=f"{prefix}/account-mapping",
            sha256=hashlib.sha256(mapping_raw).hexdigest(),
            size_bytes=len(mapping_raw),
            as_of_date=as_of,
            schema_name="statement-account-mapping",
            schema_version="1",
        ),
    ]
    ids = {a.artifact_id for a in artifacts}
    if any(r["source_artifact_id"] not in ids for r in rows):
        raise ProviderLedgerError(
            "schwab_margin_interest: a row names a source the manifest lacks"
        )
    observation = (
        "margin-interest-"
        + hashlib.sha256(
            "\n".join(
                [
                    hashlib.sha256(sums_raw).hexdigest(),
                    hashlib.sha256(mapping_raw).hexdigest(),
                    as_of.isoformat(),
                    *sorted(accounts),
                ]
            ).encode()
        ).hexdigest()[:24]
    )
    return (
        [
            {
                **row,
                "generation_id": manifests[provider_id].generation_id,
                "observation_generation_id": observation,
            }
            for row in rows
            if row["as_of_date"] <= as_of.isoformat()
        ],
        artifacts,
    )


def _quantbase_fill_closes(
    value: object, key: str = "quantbase_fill_closes"
) -> dict[str, dict[date, Decimal]]:
    """Governed daily closes of the Volatis fund's symbols (#909): hash-pinned CSVs
    (``date,close,...``), one per symbol, used to value a fill day after its fills."""

    out: dict[str, dict[date, Decimal]] = {}
    for item in _objects(value, key):
        ref = _object(item, f"{key} item")
        if set(ref) != {"symbol", "path", "sha256", "size_bytes"}:
            raise ProviderLedgerError(f"{key} reference keys differ")
        symbol = _text(ref["symbol"], f"{key}.symbol")
        if symbol in out:
            raise ProviderLedgerError(f"{key} symbol is duplicated")
        path = _absolute_regular_path(ref["path"], f"{key}.path")
        raw = path.read_bytes()
        if (
            hashlib.sha256(raw).hexdigest() != ref["sha256"]
            or len(raw) != ref["size_bytes"]
        ):
            raise ProviderLedgerError(f"{key} identity differs")
        series: dict[date, Decimal] = {}
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))):
            close = _observed_decimal(row.get("close"), "quantbase fill close")
            if close is None or close <= 0:
                raise ProviderLedgerError("quantbase fill close is not positive")
            series[date.fromisoformat(str(row["date"]))] = close
        if not series:
            raise ProviderLedgerError(f"{key} is empty")
        out[symbol] = series
    return out


def _event_completeness_declaration(
    value: object, as_of: date
) -> tuple[tuple[event_completeness.Declaration, ...], SourceArtifact]:
    """The pinned governed completeness declaration and its manifest artifact."""

    ref = _object(value, "event_completeness_declaration")
    if set(ref) != {"path", "sha256", "size_bytes"}:
        raise ProviderLedgerError("event_completeness_declaration keys differ")
    path = _absolute_regular_path(ref["path"], "event_completeness_declaration.path")
    raw = path.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest() != ref["sha256"]
        or len(raw) != ref["size_bytes"]
    ):
        raise ProviderLedgerError("event_completeness_declaration identity differs")
    try:
        declarations = event_completeness.load_declaration(raw)
    except event_completeness.EventCompletenessError as exc:
        raise ProviderLedgerError(
            f"event_completeness_declaration is invalid: {exc}"
        ) from exc
    for declaration in declarations:
        # every cited evidence file must exist with exactly the cited bytes
        for evidence_path, evidence_sha in declaration.evidence_refs:
            cited = _absolute_regular_path(evidence_path, "declaration evidence")
            if hashlib.sha256(cited.read_bytes()).hexdigest() != evidence_sha:
                raise ProviderLedgerError(
                    "event_completeness_declaration evidence differs from its cited bytes"
                )
    return declarations, SourceArtifact(
        artifact_id="event-completeness/declaration",
        sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw),
        as_of_date=as_of,
        schema_name="event-completeness-declaration",
        schema_version=str(event_completeness.SCHEMA_VERSION),
    )


def _reserve_nav_windows(value: object) -> dict[str, list[tuple[date, date, str]]]:
    """The declared reserve NAV windows (#900) from the pinned governed declaration."""

    ref = _object(value, "account_roles")
    if set(ref) != {"path", "sha256", "size_bytes"}:
        raise ProviderLedgerError("account_roles reference keys differ")
    path = _absolute_regular_path(ref["path"], "account_roles.path")
    raw = path.read_bytes()
    if (
        hashlib.sha256(raw).hexdigest() != ref["sha256"]
        or len(raw) != ref["size_bytes"]
    ):
        raise ProviderLedgerError("account_roles identity differs")
    try:
        return account_financing.reserve_nav_windows(
            account_financing.load_sleeve_roles(raw)
        )
    except account_financing.FinancingDeclarationError as exc:
        raise ProviderLedgerError(f"account_roles is invalid: {exc}") from exc


def _portfolio_fx_rates(
    value: object,
    baseline_as_of: date,
    financial_contract: Mapping[str, Any],
) -> tuple[
    str,
    dict[tuple[str, date], Decimal],
    tuple[SourceArtifact, SourceArtifact],
]:
    """Load the contract-admitted, hash-bound daily FX generation.

    The spec's owner-selection label is not authority on its own: the
    generation and manifest hash must be the financial contract's
    ``portfolio-fx-rates.current_generation`` and its rates must cover exactly
    the contract interval.  A later candidate stays unadmitted until the
    contract selects it, so no USD value is derived past the admitted end.
    """

    ref = _object(value, "portfolio_fx_rates")
    expected = {
        "catalog_sha256",
        "generation_id",
        "manifest_sha256",
        "root",
        "selection",
    }
    if set(ref) != expected:
        raise ProviderLedgerError("portfolio FX reference keys differ")
    if ref.get("selection") != "OWNER_SELECTED_YAHOO_DAILY_CLOSE_FOR_MATRIXPORT":
        raise ProviderLedgerError("portfolio FX owner selection is absent")
    root = Path(_text(ref["root"], "portfolio_fx_rates.root")).resolve()
    generation_id = _run_id(ref["generation_id"], "portfolio_fx_rates.generation_id")
    segment = _contract_fx_segment(financial_contract)
    admitted = _object(
        segment.get("current_generation"), "portfolio FX contract current_generation"
    )
    if (
        admitted.get("generation_id") != generation_id
        or admitted.get("sha256") != ref["manifest_sha256"]
    ):
        raise ProviderLedgerError(
            "portfolio FX generation is not the contract-admitted generation"
        )
    admitted_interval = _object(segment.get("interval"), "portfolio FX interval")
    generation_root = root / "generations" / generation_id
    manifest, manifest_hash, manifest_size = _manifest(
        _exact_file(
            generation_root,
            Path("generation.json"),
            "portfolio FX manifest",
        ),
        ref["manifest_sha256"],
        "portfolio FX manifest",
    )
    if (
        manifest.generation_id != generation_id
        or manifest.as_of_date > baseline_as_of
        or manifest.adapter.name != "agent-market-data-terminal-yfinance"
        or manifest.adapter.version != "1"
        or manifest.coverage.status
        is not CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
        or manifest.coverage.fact_types != ("FX_RATE",)
    ):
        raise ProviderLedgerError("portfolio FX generation authority differs")
    catalog, catalog_hash, catalog_size = _verified_json(
        _exact_file(generation_root, Path("catalog.json"), "portfolio FX catalog"),
        ref["catalog_sha256"],
        "portfolio FX catalog",
    )
    catalog_artifact = _find_manifest_artifact(
        manifest, "catalog.json", "portfolio FX catalog"
    )
    rates_artifact = _find_manifest_artifact(
        manifest, "rates.csv", "portfolio FX daily rates"
    )
    if (
        catalog_artifact.sha256 != catalog_hash
        or catalog_artifact.size_bytes != catalog_size
        or catalog.get("catalog_schema_version") != 1
        or catalog.get("source_id") != "portfolio-fx-rates"
        or catalog.get("source_provider") != "yahoo"
        or catalog.get("generation_status") != "CANDIDATE_PENDING_OWNER_SELECTION"
        or catalog.get("selector_authority") != "OWNER_SELECTION_REQUIRED"
        or catalog.get("rates_artifact_id") != "rates.csv"
        or catalog.get("tickers") != ["USDC-USD", "USDT-USD"]
        or catalog.get("quote_convention")
        != {
            "base_currency": "USD",
            "field": "Close",
            "rate_meaning": "USD_PER_ONE_SOURCE_CURRENCY_UNIT",
            "timing": "UTC_DAILY_CLOSE",
        }
    ):
        raise ProviderLedgerError("portfolio FX catalog authority differs")
    rows = _verified_csv_rows(
        _exact_file(generation_root, Path("rates.csv"), "portfolio FX daily rates"),
        rates_artifact.sha256,
        {
            "base_currency",
            "currency",
            "date",
            "field",
            "provider",
            "rate",
            "ticker",
            "timing",
        },
        "portfolio FX daily rates",
    )
    expected_columns = {
        "base_currency",
        "currency",
        "date",
        "field",
        "provider",
        "rate",
        "ticker",
        "timing",
    }
    rates: dict[tuple[str, date], Decimal] = {}
    tickers = {"USDC": "USDC-USD", "USDT": "USDT-USD"}
    for row in rows:
        currency = _text(row.get("currency"), "portfolio FX currency")
        day = _day(row.get("date"), "portfolio FX date")
        rate = _observed_decimal(row.get("rate"), "portfolio FX rate")
        if (
            set(row) != expected_columns
            or currency not in tickers
            or row.get("ticker") != tickers[currency]
            or row.get("base_currency") != "USD"
            or row.get("provider") != "yahoo"
            or row.get("field") != "Close"
            or row.get("timing") != "UTC_DAILY_CLOSE"
            or rate is None
            or rate <= 0
        ):
            raise ProviderLedgerError("portfolio FX rate row differs")
        key = (currency, day)
        if key in rates:
            raise ProviderLedgerError("portfolio FX rate is duplicated")
        rates[key] = rate
    coverage = _object(catalog.get("coverage"), "portfolio FX coverage")
    start = _day(coverage.get("observed_start"), "portfolio FX observed_start")
    end = _day(coverage.get("observed_end"), "portfolio FX observed_end")
    expected_dates = (end - start).days + 1
    if start != _day(
        admitted_interval.get("observed_start"), "portfolio FX admitted start"
    ) or end != _day(
        admitted_interval.get("observed_end"), "portfolio FX admitted end"
    ):
        raise ProviderLedgerError(
            "portfolio FX coverage differs from its contract interval"
        )
    if (
        start != manifest.coverage.observed_start
        or end != manifest.coverage.observed_end
        or coverage.get("status") != "COMPLETE_WITHIN_DECLARED_BOUNDARY"
        or coverage.get("known_gaps") != []
        or coverage.get("expected_date_count") != expected_dates
        or coverage.get("rate_count") != len(rates)
        or len(rates) != expected_dates * len(tickers)
        or set(rates)
        != {
            (currency, start + timedelta(days=offset))
            for currency in tickers
            for offset in range(expected_dates)
        }
    ):
        raise ProviderLedgerError("portfolio FX required coverage differs")
    artifacts = (
        SourceArtifact(
            artifact_id="portfolio/fx-rates/generation.json",
            sha256=manifest_hash,
            size_bytes=manifest_size,
            as_of_date=manifest.as_of_date,
            schema_name="generation-manifest",
            schema_version="1",
        ),
        SourceArtifact(
            artifact_id="portfolio/fx-rates/catalog.json",
            sha256=catalog_hash,
            size_bytes=catalog_size,
            as_of_date=manifest.as_of_date,
            schema_name="portfolio-fx-rates-catalog",
            schema_version="1",
        ),
    )
    return generation_id, rates, artifacts


def _assignment_index(
    provenance: Mapping[str, Any],
    financial_contract: Mapping[str, Any] | None = None,
) -> tuple[set[str], set[str], dict[str, list[dict[str, Any]]]]:
    accounts = {
        _text(item.get("account_id"), "account_id")
        for item in _objects(provenance.get("accounts"), "accounts")
    }
    strategies = {
        _text(item.get("strategy_id"), "strategy_id")
        for item in _objects(provenance.get("strategies"), "strategies")
    }
    assignments: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in _objects(provenance.get("assignments"), "assignments"):
        normalized = dict(item)
        if normalized.get("mapping_status") == "MAPPED" and normalized.get(
            "effective_start"
        ) in {None, ""}:
            raise ProviderLedgerError(
                "mapped assignment requires an explicit effective_start"
            )
        assignments[_text(item.get("account_id"), "assignment.account_id")].append(
            normalized
        )
    if financial_contract is not None:
        expected_start: date | None = None
        for strategy in _objects(
            financial_contract.get("strategies"), "financial MVP strategies"
        ):
            if strategy.get("strategy_id") != "robuxio-crypto":
                continue
            membership = _object(
                strategy.get("funded_membership"), "Robuxio funded_membership"
            )
            if membership.get("status") != "EVIDENCED":
                break
            expected_start = _day(
                membership.get("effective_start"),
                "Robuxio funded_membership.effective_start",
            )
            break
        if expected_start is None:
            raise ProviderLedgerError("MATRIXPORT_OWNER_FUNDING_BOUNDARY_DIFFERS")
        owner_assignments = [
            item
            for item in assignments.get(_CSV_FACT_ACCOUNT[_MATRIXPORT], [])
            if item.get("mapping_status") == "MAPPED"
            and item.get("strategy_id") == "robuxio-crypto"
        ]
        if len(owner_assignments) != 1:
            raise ProviderLedgerError("MATRIXPORT_OWNER_FUNDING_BOUNDARY_DIFFERS")
        owner_assignment = owner_assignments[0]
        if (
            _day(
                owner_assignment.get("effective_start"),
                "Matrixport owner assignment.effective_start",
            )
            != expected_start
            or owner_assignment.get("source_classification")
            != "financial_mvp_funded_membership_reconciled"
        ):
            raise ProviderLedgerError("MATRIXPORT_OWNER_FUNDING_BOUNDARY_DIFFERS")
    return accounts, strategies, assignments


def _row_day(row: Mapping[str, Any]) -> date | None:
    for field in _DATE_FIELDS:
        if row.get(field) not in {None, ""}:
            return _day(row[field], field)
    return None


def _mapped_strategy(
    row: Mapping[str, Any],
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[str | None, str]:
    account_id = str(row.get("account_id") or "")
    day = _row_day(row)
    if account_id not in accounts or day is None:
        return None, "UNMAPPED"
    active: list[str] = []
    for item in assignments.get(account_id, ()):
        strategy_id = item.get("strategy_id")
        if not isinstance(strategy_id, str) or strategy_id not in strategies:
            continue
        raw_start = item.get("effective_start")
        if raw_start in {None, ""}:
            continue
        start = _day(raw_start, "assignment.effective_start")
        raw_end = item.get("effective_end")
        end = (
            date.max
            if raw_end in {None, ""}
            else _day(raw_end, "assignment.effective_end")
        )
        if start <= day <= end:
            active.append(strategy_id)
    unique = sorted(set(active))
    return (unique[0], "MAPPED") if len(unique) == 1 else (None, "UNMAPPED")


def _point_unmapped_reason(
    row: Mapping[str, Any],
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> str:
    """Why a point-in-time row has no strategy: two active strategies are ambiguous, an
    unknown account or day is its own reason, and none active is a missing interval."""

    account_id = str(row.get("account_id") or "")
    day = _row_day(row)
    if account_id not in accounts or day is None:
        return "MAPPING_ACCOUNT_OR_DAY_UNKNOWN"
    active = {
        str(item["strategy_id"])
        for item in assignments.get(account_id, ())
        if isinstance(item.get("strategy_id"), str)
        and item["strategy_id"] in strategies
        and item.get("effective_start") not in {None, ""}
        and _day(item["effective_start"], "assignment.effective_start")
        <= day
        <= (
            date.max
            if item.get("effective_end") in {None, ""}
            else _day(item["effective_end"], "assignment.effective_end")
        )
    }
    return (
        "MAPPING_AMBIGUOUS_POINT" if len(active) > 1 else "MAPPING_NO_ACTIVE_INTERVAL"
    )


def _mapped_strategy_for_period(
    row: Mapping[str, Any],
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[str | None, str, str | None]:
    """Map an interval only when one validated strategy covers every day."""

    raw_start = row.get("period_start")
    raw_end = row.get("period_end")
    if raw_start in {None, ""} or raw_end in {None, ""}:
        return None, "UNMAPPED", "PERIOD_MAPPING_BOUNDARY_MISSING"
    start = _day(raw_start, "period_start")
    end = _day(raw_end, "period_end")
    if end < start:
        return None, "UNMAPPED", "PERIOD_MAPPING_INVALID_INTERVAL"

    selected: str | None = None
    current = start
    while current <= end:
        strategy_id, mapping_status = _mapped_strategy(
            {
                "account_id": row.get("account_id"),
                "effective_date": current.isoformat(),
            },
            accounts,
            strategies,
            assignments,
        )
        if mapping_status != "MAPPED":
            active = {
                str(item["strategy_id"])
                for item in assignments.get(str(row.get("account_id") or ""), ())
                if isinstance(item.get("strategy_id"), str)
                and item["strategy_id"] in strategies
                and item.get("effective_start") not in {None, ""}
                and _day(item["effective_start"], "assignment.effective_start")
                <= current
                <= (
                    date.max
                    if item.get("effective_end") in {None, ""}
                    else _day(item["effective_end"], "assignment.effective_end")
                )
            }
            reason = (
                "PERIOD_MAPPING_AMBIGUOUS_INTERVAL"
                if len(active) > 1
                else "PERIOD_MAPPING_MISSING_VALIDATED_INTERVAL"
            )
            return None, "UNMAPPED", reason
        if selected is None:
            selected = strategy_id
        elif selected != strategy_id:
            return None, "UNMAPPED", "PERIOD_CROSSES_STRATEGY_EPOCH"
        current += timedelta(days=1)
    return selected, "MAPPED", None


_IBKR_CAPITAL_FLOW_TYPES: Final = (
    "DEPOSIT_OR_WITHDRAWAL",
    "TRANSFER:ACATS:IN",
    "TRANSFER:INTERNAL:IN",
    "TRANSFER:INTERNAL:OUT",
)
_IBKR_CHANGE_IN_NAV_MAX_SOURCE_PRECISION: Final = Decimal("0.01")


def _assignable_strategies(
    account_id: str,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> set[str]:
    """Return the in-perimeter strategies this account is ever assigned to."""

    if account_id not in accounts:
        return set()
    return {
        strategy
        for item in assignments.get(account_id, ())
        for strategy in (item.get("strategy_id"),)
        if isinstance(strategy, str)
        and strategy in strategies
        and item.get("effective_start") not in {None, ""}
    }


def _capital_anchor_epoch_strategy(
    account_id: str,
    day: date,
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> tuple[str | None, str]:
    """Resolve the epoch a capital event funds.

    An anchor is a per-strategy fact, so the window that contains the event is
    the first answer.  Capital committed before an account's earliest epoch
    begins is that epoch's opening capital: owner rule HWM-003 makes capital
    continuous across epochs, and an account funded ahead of its strategy start
    opens holding what it was funded with.  A day after an epoch has begun but
    inside no window is a real gap and maps to nothing.
    """

    strategy_id, mapping_status = _mapped_strategy_for_account(
        account_id, day, accounts, strategies, assignments
    )
    if mapping_status == "MAPPED" or account_id not in accounts:
        return strategy_id, mapping_status
    starts: list[tuple[date, str]] = []
    for item in assignments.get(account_id, ()):
        strategy = item.get("strategy_id")
        raw_start = item.get("effective_start")
        if not isinstance(strategy, str) or strategy not in strategies:
            continue
        if raw_start in {None, ""}:
            continue
        starts.append((_day(raw_start, "assignment.effective_start"), strategy))
    if not starts:
        return None, "UNMAPPED"
    first_start = min(start for start, _strategy in starts)
    if day >= first_start:
        return None, "UNMAPPED"
    opening = {strategy for start, strategy in starts if start == first_start}
    if len(opening) != 1:
        return None, "UNMAPPED"
    return opening.pop(), "MAPPED"


def _ibkr_pre_epoch_change_in_nav(
    catalog: Mapping[str, Any], account_id: str, first_start: date
) -> tuple[Decimal, Decimal, dict[str, Any] | None]:
    """Validate source-bound pre-epoch ChangeInNAV intervals for one account.

    ``ChangeInNAV`` is the provider's accounting identity.  The normalized
    observation retains the source component keys and accounting date, so this
    function never turns an otherwise unexplained NAV difference into cash.
    """

    raw_rows = _objects(
        catalog.get("change_in_nav_observations") or [],
        "ibkr.change_in_nav_observations",
    )
    intervals: list[tuple[date, dict[str, Any], dict[str, Decimal]]] = []
    for row in raw_rows:
        if _text(row.get("account_id"), "ibkr change account_id") != account_id:
            continue
        accounting_date = _day(
            row.get("accounting_date"), "ibkr change accounting_date"
        )
        if accounting_date >= first_start:
            continue
        _text(row.get("source_artifact_id"), "ibkr change source_artifact_id")
        _text(row.get("source_record_id"), "ibkr change source_record_id")
        _text(row.get("currency"), "ibkr change currency")
        opening = _decimal(row.get("opening_nav"), "ibkr change opening_nav")
        ending = _decimal(row.get("ending_nav"), "ibkr change ending_nav")
        tolerance = (
            _decimal(row.get("identity_tolerance"), "ibkr change identity_tolerance")
            if row.get("identity_tolerance") is not None
            else Decimal(0)
        )
        if tolerance < 0:
            raise ProviderLedgerError("IBKR_PRE_EPOCH_INVALID_IDENTITY_TOLERANCE")
        if tolerance > _IBKR_CHANGE_IN_NAV_MAX_SOURCE_PRECISION:
            raise ProviderLedgerError("IBKR_PRE_EPOCH_INVALID_IDENTITY_TOLERANCE")
        components: dict[str, Decimal] = {}
        for component in _objects(
            row.get("components") or [], "ibkr change components"
        ):
            key = _text(
                component.get("source_component_key"), "ibkr change component key"
            )
            if key in components:
                raise ProviderLedgerError("IBKR_PRE_EPOCH_DUPLICATE_COMPONENT")
            if key == "twr":
                raise ProviderLedgerError("IBKR_PRE_EPOCH_NONADDITIVE_COMPONENT")
            components[key] = _decimal(
                component.get("value"), "ibkr change component value"
            )
        if abs(opening + sum(components.values(), Decimal(0)) - ending) > tolerance:
            raise ProviderLedgerError("IBKR_PRE_EPOCH_UNRECONCILED_INTERVAL")
        intervals.append((accounting_date, row, components))

    intervals.sort(key=lambda item: item[0])
    if len({item[0] for item in intervals}) != len(intervals):
        raise ProviderLedgerError("IBKR_PRE_EPOCH_DUPLICATE_ACCOUNTING_DATE")
    for previous, current in zip(intervals, intervals[1:]):
        if current[0] not in {
            previous[0] + timedelta(days=1),
            _ibkr_next_weekday(previous[0]),
        }:
            raise ProviderLedgerError("IBKR_PRE_EPOCH_ACCOUNTING_GAP")
        prior_ending = _decimal(previous[1].get("ending_nav"), "ibkr change ending_nav")
        current_opening = _decimal(
            current[1].get("opening_nav"), "ibkr change opening_nav"
        )
        if prior_ending != current_opening:
            raise ProviderLedgerError("IBKR_PRE_EPOCH_ACCOUNTING_GAP")
    if not intervals:
        return Decimal(0), Decimal(0), None
    source_cash = sum(
        (
            components.get("depositsWithdrawals", Decimal(0))
            + components.get("internalCashTransfers", Decimal(0))
            for _day_value, _row, components in intervals
        ),
        Decimal(0),
    )
    in_kind = sum(
        (
            components.get("assetTransfers", Decimal(0))
            for _day_value, _row, components in intervals
        ),
        Decimal(0),
    )
    return source_cash, in_kind, intervals[-1][1]


def _ibkr_next_weekday(day: date) -> date:
    """Match the Flex history producer's declared weekday source calendar."""

    candidate = day + timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def _ibkr_capital_anchors(
    generation_id: str,
    catalog: Mapping[str, Any],
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[dict[str, Any]]:
    """Reconcile pre-epoch IBKR capital, then retain later flow behavior.

    A single flow row is not a capital event, and the date a row is entered is
    not the date its capital exists.  IBKR credits a deposit advance against a
    pending wire and reverses it later: the advance and its reversal share an
    event date but recognise eight days apart, and the account's NAV rose by
    the advance on the day it recognised.  Netting the recognition date is what
    reproduces the capital NAV actually holds; netting the entry date hides it.
    Small end-of-month adjustments still offset, because they recognise
    together.

    Internal transfers between the owner's own statement accounts are capital
    events for the receiving account even though they are not external capital
    for the household: strategies are mapped to accounts, so an account funded
    by its sibling is funded.  The external/internal distinction stays on the
    flow rows, which carry ``capital_disposition``.

    Before an epoch begins, net capital is reconciled over the entire source
    interval.  Its governed final account NAV is distinct from capital: a
    covered source P-and-L component may change NAV, but never contribution.
    An in-kind contribution is admitted only at the normalized
    ``assetTransfers`` market value.  The existing per-recognition-date flow
    behavior begins at the epoch boundary and remains unchanged.
    """

    flow_rows = _objects(catalog.get("flows") or [], "ibkr.flows")
    nav_rows = _objects(catalog.get("nav_observations") or [], "ibkr.nav_observations")
    nav_by_account_day: dict[tuple[str, date], Decimal] = {}
    for row in nav_rows:
        account_id = _text(row.get("account_id"), "ibkr nav account_id")
        day = _day(row.get("as_of_date"), "ibkr nav as_of_date")
        value = _observed_decimal(
            _object(row.get("nav"), "ibkr nav").get("value"), "ibkr nav value"
        )
        if value is None:
            continue
        key = (account_id, day)
        if nav_by_account_day.setdefault(key, value) != value:
            raise ProviderLedgerError("ibkr account NAV has conflicting duplicates")

    # Keyed by recognition date; each entry keeps its own event date so the
    # anchor can still report when the capital was committed.
    by_day: dict[
        str, dict[date, list[tuple[Mapping[str, Any], str, Decimal, date]]]
    ] = defaultdict(lambda: defaultdict(list))
    unquantified: set[str] = set()
    for row in flow_rows:
        if row.get("flow_type") not in _IBKR_CAPITAL_FLOW_TYPES:
            continue
        if row.get("provider_account_scope") != "STATEMENT_ACCOUNT":
            continue
        account_id = _text(row.get("account_id"), "ibkr flow account_id")
        raw_amount = row.get("amount")
        # An in-kind ACATS transfer carries no money at all, and a money
        # observation the provider declares unavailable carries no value.
        # Either way this account has a capital event no arithmetic can net.
        if not isinstance(raw_amount, Mapping):
            unquantified.add(account_id)
            continue
        amount = _observed_decimal(raw_amount, "ibkr flow amount")
        if amount is None:
            unquantified.add(account_id)
            continue
        currency = _text(raw_amount.get("currency"), "ibkr flow currency")
        event_day = _day(row.get("event_date"), "ibkr flow event_date")
        recognition_day = _day(
            row.get("nav_recognition_date") or row["event_date"],
            "ibkr flow nav_recognition_date",
        )
        if recognition_day < event_day:
            raise ProviderLedgerError(
                "ibkr capital event recognises before it is entered"
            )
        by_day[account_id][recognition_day].append((row, currency, amount, event_day))

    source_accounts = {
        _text(row.get("account_id"), "ibkr change account_id")
        for row in _objects(
            catalog.get("change_in_nav_observations") or [],
            "ibkr.change_in_nav_observations",
        )
    }

    def first_epoch(account_id: str) -> tuple[date, str] | None:
        starts = [
            (_day(item["effective_start"], "assignment.effective_start"), strategy)
            for item in assignments.get(account_id, ())
            for strategy in (item.get("strategy_id"),)
            if isinstance(strategy, str)
            and strategy in strategies
            and item.get("effective_start") not in {None, ""}
        ]
        if not starts:
            return None
        first_start = min(start for start, _strategy in starts)
        opening = {strategy for start, strategy in starts if start == first_start}
        return (first_start, opening.pop()) if len(opening) == 1 else None

    def anchor(
        account_id: str,
        rows: Sequence[tuple[Mapping[str, Any], str, Decimal, date]],
        currency: str,
        amount: Decimal,
        recognition_day: date,
        event_day: date,
        strategy_id: str | None,
        mapping_status: str,
        *,
        opening_nav: Decimal | None = None,
        opening_source: Mapping[str, Any] | None = None,
        mapping_basis: str = "NET_STATEMENT_ACCOUNT_CAPITAL_ON_PROVIDER_EVENT_DATE",
    ) -> dict[str, Any]:
        source_record_id = (
            _text(
                opening_source.get("source_record_id"), "ibkr change source_record_id"
            )
            if opening_source is not None
            else f"{account_id}:{recognition_day.isoformat()}"
        )
        source_artifact_id = (
            _text(
                opening_source.get("source_artifact_id"),
                "ibkr change source_artifact_id",
            )
            if opening_source is not None
            else _text(
                rows[0][0].get("source_artifact_id"), "ibkr flow source_artifact_id"
            )
        )
        result: dict[str, Any] = {
            "account_id": account_id,
            "amount": {
                "currency": currency,
                "status": "AVAILABLE",
                "value": format(amount.normalize(), "f"),
            },
            "capital_type": "OPENING_CAPITAL_ANCHOR",
            "event_date": event_day.isoformat(),
            "evidence_layer": "ACCOUNT_LIVE",
            "generation_id": generation_id,
            "mapping_basis": mapping_basis,
            "mapping_status": mapping_status,
            "nav_recognition_date": recognition_day.isoformat(),
            "provider_id": "ibkr",
            "record_id": f"ibkr-capital-anchor:{source_record_id}",
            "source_artifact_id": source_artifact_id,
            "source_record_id": source_record_id,
            "strategy_id": strategy_id,
            "nav_source_artifact_id": "normalized/ibkr-catalog.json",
        }
        if opening_nav is not None:
            result["opening_nav"] = {
                "currency": currency,
                "status": "AVAILABLE",
                "value": format(opening_nav.normalize(), "f"),
            }
        if opening_source is not None:
            result["opening_nav_accounting_date"] = _text(
                opening_source.get("accounting_date"), "ibkr change accounting_date"
            )
            result["opening_nav_source_record_id"] = source_record_id
        return result

    anchors: list[dict[str, Any]] = []
    for account_id in sorted(set(by_day) | source_accounts):
        if account_id in unquantified and account_id not in source_accounts:
            continue
        # An anchor names the strategy it funds.  An account the product never
        # assigns to a strategy has no epoch to name, so it yields no anchors
        # rather than anchors nothing can attribute.
        if not _assignable_strategies(account_id, accounts, strategies, assignments):
            continue
        opened = False
        epoch = first_epoch(account_id)
        if epoch is not None:
            first_start, opening_strategy = epoch
            pre_rows = [
                item
                for day in sorted(by_day[account_id])
                if day < first_start
                for item in by_day[account_id][day]
            ]
            source_cash, in_kind, opening_source = _ibkr_pre_epoch_change_in_nav(
                catalog, account_id, first_start
            )
            pre_currencies = {currency for _row, currency, _amount, _event in pre_rows}
            if len(pre_currencies) > 1:
                raise ProviderLedgerError("ibkr pre-epoch capital mixes currencies")
            pre_currency = (
                pre_currencies.pop()
                if pre_currencies
                else _text(opening_source.get("currency"), "ibkr change currency")
                if opening_source is not None
                else None
            )
            cash_capital = sum(
                (
                    amount
                    for row, _currency, amount, _event in pre_rows
                    if row.get("flow_type") != "TRANSFER:ACATS:IN"
                ),
                Decimal(0),
            )
            if opening_source is not None and cash_capital != source_cash:
                raise ProviderLedgerError("IBKR_PRE_EPOCH_CAPITAL_SOURCE_MISMATCH")
            reconciled_capital = cash_capital + in_kind
            if reconciled_capital < 0:
                raise ProviderLedgerError(
                    "ibkr account returns capital before it is funded"
                )
            if reconciled_capital > 0:
                final_navs = [
                    (day, value)
                    for (nav_account, day), value in nav_by_account_day.items()
                    if nav_account == account_id and day < first_start
                ]
                if not final_navs:
                    raise ProviderLedgerError("IBKR_OPENING_NAV_UNAVAILABLE")
                opening_day, opening_nav = max(final_navs)
                if opening_nav <= 0:
                    raise ProviderLedgerError("IBKR_OPENING_NAV_UNAVAILABLE")
                if opening_source is None:
                    if opening_nav != reconciled_capital:
                        raise ProviderLedgerError(
                            "IBKR_PRE_EPOCH_UNEXPLAINED_OPENING_VALUE"
                        )
                else:
                    source_day = _day(
                        opening_source.get("accounting_date"),
                        "ibkr change accounting_date",
                    )
                    source_nav = _decimal(
                        opening_source.get("ending_nav"), "ibkr change ending_nav"
                    )
                    if source_day != opening_day or source_nav != opening_nav:
                        raise ProviderLedgerError("IBKR_PRE_EPOCH_ACCOUNTING_GAP")
                if pre_currency is None:
                    raise ProviderLedgerError("IBKR_PRE_EPOCH_CURRENCY_UNAVAILABLE")
                event_day = max(
                    (event for _row, _currency, _amount, event in pre_rows),
                    default=opening_day,
                )
                anchors.append(
                    anchor(
                        account_id,
                        pre_rows,
                        pre_currency,
                        reconciled_capital,
                        opening_day,
                        event_day,
                        opening_strategy,
                        "MAPPED",
                        opening_nav=opening_nav,
                        opening_source=opening_source,
                        mapping_basis="RECONCILED_PRE_EPOCH_STATEMENT_CAPITAL",
                    )
                )
                opened = True
        for day in sorted(by_day[account_id]):
            if epoch is not None and day < epoch[0]:
                continue
            rows = by_day[account_id][day]
            currencies = {currency for _row, currency, _amount, _event in rows}
            if len(currencies) != 1:
                raise ProviderLedgerError(
                    "ibkr capital events mix currencies on one recognition date"
                )
            currency = currencies.pop()
            net = sum((amount for _row, _currency, amount, _event in rows), Decimal(0))
            if net == 0:
                # An advance and its reversal, or offsetting adjustments.
                continue
            if opened:
                # Only the opening is an anchor.  Unlike Quantbase, whose
                # anchors come from fund activity the ledger does not project
                # as flows, every later IBKR capital movement is already a
                # flow row: emitting it again as a STRATEGY_CAPITAL_ALLOCATION
                # would add the same money to invested capital twice.
                break
            if net < 0:
                raise ProviderLedgerError(
                    "ibkr account returns capital before it is funded"
                )
            # The day's capital is committed once its last component is entered,
            # and recognised on the grouping date.
            recognition_day = day
            event_day = max(event for _row, _currency, _amount, event in rows)
            strategy_id, mapping_status = _capital_anchor_epoch_strategy(
                account_id, recognition_day, accounts, strategies, assignments
            )
            if not opened and net > 0:
                recognized_nav = nav_by_account_day.get((account_id, recognition_day))
                if recognized_nav is None or recognized_nav <= 0:
                    raise ProviderLedgerError(
                        "IBKR_OPENING_NAV_UNAVAILABLE: the account holds no "
                        "positive NAV on the day its capital is recognized"
                    )
                anchors.append(
                    anchor(
                        account_id,
                        rows,
                        currency,
                        net,
                        recognition_day,
                        event_day,
                        strategy_id,
                        mapping_status,
                        opening_nav=recognized_nav,
                    )
                )
                opened = True
    anchors.sort(
        key=lambda item: (str(item["nav_recognition_date"]), str(item["record_id"]))
    )
    return anchors


def _schwab_transactions_within_cutoff(
    rows: Sequence[dict[str, Any]],
    financial_cutoff: date | None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Bound native transactions before mapping, pairing or valuing them."""
    if financial_cutoff is None:
        return list(rows)
    retained = []
    for row in rows:
        source_dates = {
            field: row[field]
            for field in _DATE_FIELDS
            if row.get(field) not in {None, ""}
        }
        if any(
            _day(value, field) > financial_cutoff
            for field, value in source_dates.items()
        ):
            _excluded_source_row(
                cutoff_findings,
                "schwab",
                "transactions",
                str(row.get("source_artifact_id", "")),
                row,
                _day(next(iter(source_dates.values())), "Schwab source date"),
                financial_cutoff,
                original_source_dates=source_dates,
            )
        else:
            retained.append(row)
    return retained


class _SchwabPositionObservation(NamedTuple):
    """One selected holdings point, never an extension of daily finality."""

    observed_at: datetime
    financial_observation_date: date
    artifact: SourceArtifact
    record_ids: frozenset[str]
    valuation_cutoff: date | None = None
    # position rows derived at the cutoff from a later snapshot, re-verified here
    derived_record_ids: frozenset[str] = frozenset()


def _schwab_position_observation(
    catalog: Mapping[str, Any],
    manifest: GenerationManifest | None,
    root: Path | None,
    requested_as_of: date | None,
) -> _SchwabPositionObservation | None:
    metadata = catalog.get("position_snapshot_as_of")
    if (
        requested_as_of is None
        or manifest is None
        or root is None
        or not isinstance(metadata, dict)
        or "observed_at" not in metadata
    ):
        # Manual/legacy observations have no independently selected point proof.
        return None
    label = "Schwab position observation"
    clock = _text(metadata["observed_at"], label)
    try:
        observed_at = datetime.fromisoformat(clock)
    except ValueError as exc:
        raise ProviderLedgerError(f"{label} clock is invalid") from exc
    if observed_at.tzinfo is None or observed_at.utcoffset() is None:
        raise ProviderLedgerError(f"{label} clock must be timezone-aware")
    # Keep the native UTC capture date for generation/catalog/artifact identity.
    # Schwab's financial observation day is the established New York business
    # calendar, so selection at the midnight boundary uses that separately.
    day = observed_at.date()
    financial_observation_date = observed_at.astimezone(
        ZoneInfo("America/New_York")
    ).date()
    valuation_cutoff: date | None = None
    if "valuation_cutoff" in metadata:
        # Explicit financial day of a post-cutoff capture; absent, the New York
        # day of the clock stays the financial day (legacy generations).
        valuation_cutoff = _day(metadata["valuation_cutoff"], label)
        if valuation_cutoff > financial_observation_date:
            raise ProviderLedgerError(
                f"{label} valuation cutoff is later than the observation"
            )
        financial_observation_date = valuation_cutoff
    if (
        manifest.verification is not VerificationStatus.VERIFIED
        or manifest.adapter.name != "quant-engine-schwab"
        or manifest.as_of_date != day
        or catalog.get("as_of_date") != day.isoformat()
        or catalog.get("catalog_schema_version") not in {2, 3}
    ):
        raise ProviderLedgerError(f"{label} generation/date/schema differs")
    catalog_artifacts = [
        artifact
        for artifact in manifest.artifacts
        if artifact.artifact_id
        in {"normalized/schwab-generation.json", "schwab-generation.json"}
        and artifact.schema_name == "schwab-generation-catalog"
        and artifact.schema_version == str(catalog["catalog_schema_version"])
        and artifact.as_of_date == day
    ]
    if len(catalog_artifacts) != 1:
        raise ProviderLedgerError(f"{label} selected catalog artifact differs")
    selected, _, size = _verified_json(
        _exact_file(
            root / "generations" / manifest.generation_id,
            Path("schwab-generation.json"),
            label,
        ),
        catalog_artifacts[0].sha256,
        label,
    )
    if size != catalog_artifacts[0].size_bytes or selected != catalog:
        raise ProviderLedgerError(f"{label} selected catalog bytes differ")
    try:
        artifacts = [
            SourceArtifact.from_dict(row)
            for row in _objects(catalog.get("source_artifacts"), label)
        ]
    except (TypeError, ValueError) as exc:
        raise ProviderLedgerError(f"{label} source artifacts are invalid") from exc
    points = [a for a in artifacts if a.schema_name == "schwab-api-current-snapshot"]
    if len(points) != 1:
        raise ProviderLedgerError(
            f"{label} selected snapshot artifact is absent or ambiguous"
        )
    artifact = points[0]
    transport = catalog.get("current_transport")
    if (
        artifact.schema_version not in {"1", "2"}
        or artifact.as_of_date != day
        or artifact.size_bytes < 1
        or [a for a in manifest.artifacts if a.artifact_id == artifact.artifact_id]
        != [artifact]
        or len([a for a in artifacts if a.artifact_id == artifact.artifact_id]) != 1
        or transport not in {"WEB_CONTRACT", "DEVELOPER_API"}
        or (artifact.schema_version == "1" and transport != "DEVELOPER_API")
    ):
        raise ProviderLedgerError(
            f"{label} selected snapshot binding/transport differs"
        )
    accounts = _objects(catalog.get("accounts"), label)
    account_ids = {_text(row.get("account_id"), label) for row in accounts}
    current = _objects(catalog.get("current_accounts"), label)
    if (
        not account_ids
        or len(account_ids) != len(accounts)
        or len(current) != len(account_ids)
        or {row.get("account_id") for row in current} != account_ids
        or any(row.get("observed_at") != clock for row in current)
    ):
        raise ProviderLedgerError(f"{label} account/clock scope differs")
    record_ids: set[str] = set()
    position_accounts: set[str] = set()
    derived_rows: list[Mapping[str, Any]] = []
    for row in _objects(catalog.get("positions"), label):
        if "as_of_basis" in row or row.get("evidence_class") == schwab.DERIVED_BASIS:
            derived_rows.append(row)
            continue
        account_id = _text(row.get("account_id"), label)
        security_id = _text(row.get("security_id"), label)
        symbol = _text(row.get("symbol"), label)
        record_id = _text(row.get("record_id"), label)
        native_identity = {
            "account_id": account_id,
            "as_of_date": day.isoformat(),
            "security_id": security_id,
        }
        expected_id = (
            "position-"
            + hashlib.sha256(canonical_json_bytes(native_identity)).hexdigest()[:24]
        )
        if (
            account_id not in account_ids
            or record_id != expected_id
            or record_id in record_ids
            or security_id
            != "security-schwab-" + hashlib.sha256(symbol.encode()).hexdigest()[:24]
            or row.get("as_of_date") != day.isoformat()
            or row.get("observed_at") != clock
            or row.get("source_artifact_id", artifact.artifact_id)
            != artifact.artifact_id
            or row.get("evidence_class")
            != (
                "WCH_CURRENT"
                if transport == "WEB_CONTRACT"
                else "DEVELOPER_API_CURRENT"
            )
        ):
            raise ProviderLedgerError(
                f"{label} position record/date/clock scope differs"
            )
        record_ids.add(record_id)
        position_accounts.add(account_id)
    if catalog.get("current_position_account_count") != len(position_accounts):
        raise ProviderLedgerError(f"{label} position account count differs")
    derived_ids: frozenset[str] = frozenset()
    if derived_rows:
        if valuation_cutoff is None:
            raise ProviderLedgerError(
                f"{label} derived positions need an explicit valuation cutoff"
            )
        try:
            derived_ids = frozenset(
                schwab.admit_derived_position_rows(
                    derived_rows,
                    accepted_accounts=account_ids,
                    transactions=_objects(catalog.get("transactions"), label),
                    valuation_cutoff=valuation_cutoff,
                    # The export page is dated in New York time, so compare it to the
                    # snapshot's New York day, not the UTC day of the clock.
                    snapshot_day=observed_at.astimezone(
                        ZoneInfo("America/New_York")
                    ).date(),
                    artifact_schemas={a.artifact_id: a.schema_name for a in artifacts},
                    transaction_history=_object(
                        _object(catalog.get("coverage"), label).get(
                            "transaction_history"
                        ),
                        label,
                    ),
                    nav_observations=_objects(
                        catalog.get("nav_observations", []), label
                    ),
                )
            )
        except schwab.SchwabDerivedPositionError as exc:
            raise ProviderLedgerError(
                f"{label} derived position refused: {exc}"
            ) from exc
        if derived_ids & record_ids:
            raise ProviderLedgerError(f"{label} position record identifiers collide")
    if financial_observation_date > requested_as_of:
        return None
    return _SchwabPositionObservation(
        observed_at,
        financial_observation_date,
        artifact,
        frozenset(record_ids),
        valuation_cutoff,
        derived_ids,
    )


class _CsvFactContext(NamedTuple):
    """The shared inputs of one CSV-derived (Matrixport / Quantbase) fact builder."""

    provider_id: str
    generation_id: str
    manifest: GenerationManifest
    catalog: Mapping[str, Any]
    root: Path
    accounts: set[str]
    strategies: set[str]
    assignments: Mapping[str, Sequence[Mapping[str, Any]]]
    fx_rates: (
        tuple[
            str,
            Mapping[tuple[str, date], Decimal],
            tuple[SourceArtifact, SourceArtifact],
        ]
        | None
    )
    financial_cutoff: date | None
    exceptions: list[dict[str, Any]]
    fill_closes: Mapping[str, Mapping[date, Decimal]] | None = None
    position_closes: Mapping[str, Mapping[date, Decimal]] | None = None
    rollback: Mapping[str, Any] | None = None


def _csv_matrixport_capital_anchors(ctx: _CsvFactContext) -> list[dict[str, Any]]:
    return _matrixport_capital_anchors(
        ctx.generation_id,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.accounts,
        ctx.strategies,
        ctx.assignments,
        fx_rates=ctx.fx_rates,
        financial_cutoff=ctx.financial_cutoff,
        cutoff_findings=ctx.exceptions,
    )


def _csv_matrixport_nav_observations(ctx: _CsvFactContext) -> list[dict[str, Any]]:
    return _matrixport_nav_observations(
        ctx.generation_id,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.accounts,
        ctx.strategies,
        ctx.assignments,
        fx_rates=ctx.fx_rates,
        financial_cutoff=ctx.financial_cutoff,
        cutoff_findings=ctx.exceptions,
    )


def _csv_matrixport_positions(ctx: _CsvFactContext) -> list[dict[str, Any]]:
    return _matrixport_positions(
        ctx.generation_id,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.accounts,
        ctx.strategies,
        ctx.assignments,
        fx_rates=ctx.fx_rates,
        financial_cutoff=ctx.financial_cutoff,
        cutoff_findings=ctx.exceptions,
    )


def _csv_quantbase_flows(ctx: _CsvFactContext) -> list[dict[str, Any]]:
    return _quantbase_flows(
        ctx.generation_id,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.accounts,
        ctx.strategies,
        ctx.assignments,
        financial_cutoff=ctx.financial_cutoff,
        cutoff_findings=ctx.exceptions,
    )


def _csv_quantbase_capital_anchors(ctx: _CsvFactContext) -> list[dict[str, Any]]:
    return _quantbase_capital_anchors(
        ctx.generation_id,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.accounts,
        ctx.strategies,
        ctx.assignments,
        financial_cutoff=ctx.financial_cutoff,
        cutoff_findings=ctx.exceptions,
    )


def _csv_quantbase_nav_observations(ctx: _CsvFactContext) -> list[dict[str, Any]]:
    return _quantbase_nav_observations(
        ctx.generation_id,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.accounts,
        ctx.strategies,
        ctx.assignments,
        financial_cutoff=ctx.financial_cutoff,
        cutoff_findings=ctx.exceptions,
        fill_closes=ctx.fill_closes,
    )


def _csv_quantbase_positions(ctx: _CsvFactContext) -> list[dict[str, Any]]:
    return _quantbase_positions(
        ctx.generation_id,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.accounts,
        ctx.strategies,
        ctx.assignments,
        financial_cutoff=ctx.financial_cutoff,
        fill_closes=ctx.position_closes,
        rollback=ctx.rollback,
    )


def _csv_quantbase_cash_activity(ctx: _CsvFactContext) -> list[dict[str, Any]]:
    return _quantbase_cash_activity(
        ctx.provider_id,
        ctx.generation_id,
        ctx.manifest,
        ctx.catalog,
        ctx.root,
        ctx.accounts,
        ctx.strategies,
        ctx.assignments,
        financial_cutoff=ctx.financial_cutoff,
        cutoff_findings=ctx.exceptions,
    )


_CSV_FACT_BUILDERS: Final = {
    (_MATRIXPORT, "capital_anchors"): _csv_matrixport_capital_anchors,
    (_MATRIXPORT, "nav_observations"): _csv_matrixport_nav_observations,
    (_MATRIXPORT, "positions"): _csv_matrixport_positions,
    (_QUANTBASE, "capital_anchors"): _csv_quantbase_capital_anchors,
    (_QUANTBASE, "flows"): _csv_quantbase_flows,
    (_QUANTBASE, "nav_observations"): _csv_quantbase_nav_observations,
    (_QUANTBASE, "positions"): _csv_quantbase_positions,
    (_QUANTBASE, "transactions"): _csv_quantbase_cash_activity,
}


def _project_account_facts(
    provider_id: str,
    generation_id: str,
    catalog: Mapping[str, Any],
    accounts: set[str],
    strategies: set[str],
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    manifest: GenerationManifest | None = None,
    root: Path | None = None,
    fx_rates: tuple[
        str,
        Mapping[tuple[str, date], Decimal],
        tuple[SourceArtifact, SourceArtifact],
    ]
    | None = None,
    financial_cutoff: date | None = None,
    *,
    requested_as_of: date | None = None,
    fill_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
    position_closes: Mapping[str, Mapping[date, Decimal]] | None = None,
    rollback: Mapping[str, Any] | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    projections: dict[str, list[dict[str, Any]]] = defaultdict(list)
    exceptions: list[dict[str, Any]] = []
    if provider_id not in _ACCOUNT_FACTS:
        raise ProviderLedgerError(f"unknown provider fact mapping: {provider_id}")
    position_observation = (
        _schwab_position_observation(catalog, manifest, root, requested_as_of)
        if provider_id == "schwab"
        else None
    )
    if position_observation is not None and (
        manifest is None or manifest.generation_id != generation_id
    ):
        raise ProviderLedgerError(
            "Schwab position observation selected generation differs"
        )
    if provider_id == "ibkr" and financial_cutoff is not None:
        # Anchors consume NAV, recognition-dated flows and ChangeInNAV. Cut all
        # three before reconciliation; a future unquantified flow must not erase
        # an otherwise evidenced opening anchor.
        bounded = dict(catalog)
        for fact_type in ("flows", "nav_observations", "change_in_nav_observations"):
            retained_source = []
            for row in _objects(catalog.get(fact_type, []), f"ibkr.{fact_type}"):
                dates = [
                    _day(row[key], key)
                    for key in (
                        *_DATE_FIELDS,
                        "accounting_date",
                        "report_date",
                        "nav_recognition_date",
                    )
                    if row.get(key) not in {None, ""}
                ]
                if dates and max(dates) > financial_cutoff:
                    _excluded_source_row(
                        exceptions,
                        provider_id,
                        fact_type,
                        str(row.get("source_artifact_id", "")),
                        row,
                        _row_day(row) or max(dates),
                        financial_cutoff,
                    )
                else:
                    retained_source.append(row)
            bounded[fact_type] = retained_source
        catalog = bounded
    for source_fact in _ACCOUNT_FACTS[provider_id]:
        target_fact = "flows" if source_fact == "cash_flows" else source_fact
        if provider_id == "ibkr" and source_fact == "capital_anchors":
            rows = _ibkr_capital_anchors(
                generation_id, catalog, accounts, strategies, assignments
            )
            projections[target_fact].extend(rows)
            for row in rows:
                if row["mapping_status"] == "UNMAPPED":
                    exceptions.append(
                        {
                            "account_in_provenance": row["account_id"] in accounts,
                            "effective_date": row["event_date"],
                            "fact_type": target_fact,
                            "provider_id": provider_id,
                            "record_id": row["record_id"],
                            "status": "UNMAPPED",
                        }
                    )
            continue
        if provider_id in _CSV_FACT_ACCOUNT and source_fact in {
            "capital_anchors",
            "flows",
            "nav_observations",
            "positions",
            "transactions",
        }:
            if manifest is None or root is None:
                raise ProviderLedgerError(
                    f"{provider_id} CSV facts require a manifest and root"
                )
            builder = _CSV_FACT_BUILDERS.get((provider_id, source_fact))
            if builder is None:
                raise ProviderLedgerError(
                    f"unsupported CSV fact mapping: {provider_id}.{source_fact}"
                )
            rows = builder(
                _CsvFactContext(
                    provider_id,
                    generation_id,
                    manifest,
                    catalog,
                    root,
                    accounts,
                    strategies,
                    assignments,
                    fx_rates,
                    financial_cutoff,
                    exceptions,
                    fill_closes,
                    position_closes,
                    rollback,
                )
            )
            projections[target_fact].extend(rows)
            for row in rows:
                if row["mapping_status"] == "UNMAPPED":
                    exceptions.append(
                        {
                            "account_in_provenance": row["account_id"] in accounts,
                            "effective_date": row.get("as_of_date")
                            or row.get("event_date"),
                            "fact_type": target_fact,
                            "provider_id": provider_id,
                            "record_id": row["record_id"],
                            "status": "UNMAPPED",
                        }
                    )
            continue
        if source_fact not in catalog:
            if (
                provider_id == "ibkr"
                and source_fact in _NATIVE_LEVERAGE_OBSERVATION_FACTS
            ):
                # Older accepted IBKR generations predate these optional
                # source collections. Their absence is not a zero balance or
                # an admission failure; it is simply no native observation.
                continue
            raise ProviderLedgerError(
                f"declared provider fact collection is missing: "
                f"{provider_id}.{source_fact}"
            )
        rows = _objects(catalog[source_fact], f"{provider_id}.{source_fact}")
        native_leverage_observation = (
            provider_id == "ibkr" and source_fact in _NATIVE_LEVERAGE_OBSERVATION_FACTS
        )
        current_journal_transfers: dict[str, dict[str, str]] = {}
        if provider_id == "schwab" and source_fact == "transactions":
            rows = _schwab_transactions_within_cutoff(
                rows, financial_cutoff, exceptions
            )
            current_journal_transfers = _schwab_current_journal_transfers(
                catalog, rows, manifest
            )
        for row in rows:
            account_id = str(row.get("account_id") or "")
            mapping_row = row
            mapping_reason: str | None = None
            if provider_id == "schwab" and source_fact == "transactions":
                mapping_row = {
                    "account_id": account_id,
                    "effective_date": row.get("effective_date")
                    or row.get("event_date"),
                }
            if native_leverage_observation:
                source_dates = {
                    field: str(row[field])
                    for field in _NATIVE_LEVERAGE_DATE_FIELDS
                    if row.get(field) not in {None, ""}
                }
                parsed_dates = {
                    field: _day(value, f"{source_fact}.{field}")
                    for field, value in source_dates.items()
                }
                if financial_cutoff is not None and any(
                    value > financial_cutoff for value in parsed_dates.values()
                ):
                    _excluded_source_row(
                        exceptions,
                        provider_id,
                        source_fact,
                        str(row.get("source_artifact_id", "")),
                        row,
                        max(parsed_dates.values()),
                        financial_cutoff,
                        original_source_dates=source_dates,
                    )
                    continue
                mapping_day = next(
                    (
                        parsed_dates[field]
                        for field in (
                            "effective_date",
                            "event_date",
                            "value_date",
                            "as_of_date",
                            "period_end",
                            "period_start",
                        )
                        if field in parsed_dates
                    ),
                    None,
                )
                mapping_row = {
                    "account_id": account_id,
                    **(
                        {}
                        if mapping_day is None
                        else {"effective_date": mapping_day.isoformat()}
                    ),
                }
            day = _row_day(mapping_row)
            if (
                provider_id == "ibkr"
                and source_fact == "flows"
                and row.get("provider_account_scope") != "STATEMENT_ACCOUNT"
            ) or (
                native_leverage_observation
                and (
                    row.get("source_account_scope") != "STATEMENT_ACCOUNT"
                    or row.get("mapping_status") == "UNMAPPED"
                )
            ):
                strategy_id, mapping_status = None, "UNMAPPED"
                if native_leverage_observation:
                    mapping_reason = "SOURCE_ACCOUNT_SCOPE_UNMAPPED"
            elif native_leverage_observation and (
                "period_start" in row or "period_end" in row
            ):
                strategy_id, mapping_status, mapping_reason = (
                    _mapped_strategy_for_period(row, accounts, strategies, assignments)
                )
            else:
                strategy_id, mapping_status = _mapped_strategy(
                    mapping_row, accounts, strategies, assignments
                )
                if native_leverage_observation and mapping_status == "UNMAPPED":
                    mapping_reason = _point_unmapped_reason(
                        mapping_row, accounts, strategies, assignments
                    )
            source_id = _text(
                row.get("record_id"), f"{provider_id}.{source_fact}.record_id"
            )
            record: dict[str, Any] = {
                "account_id": account_id,
                "evidence_layer": "ACCOUNT_LIVE",
                "generation_id": generation_id,
                "mapping_status": mapping_status,
                "provider_id": provider_id,
                "record_id": f"{provider_id}:{source_id}",
                "source_record_id": source_id,
                "strategy_id": strategy_id,
            }
            if native_leverage_observation:
                native_source_record_id = row.get("source_record_id")
                record = {
                    **row,
                    **record,
                    "source_record_id": source_id,
                }
                if native_source_record_id is not None:
                    record["native_source_record_id"] = native_source_record_id
                if mapping_reason is not None:
                    record["mapping_reason"] = mapping_reason
            else:
                for field in (
                    "amount",
                    "as_of_date",
                    "effective_date",
                    "event_date",
                    "execution_price",
                    "flow_type",
                    "kind",
                    "market_value",
                    "nav_recognition_date",
                    "nav",
                    "price",
                    "quantity",
                    "security_id",
                    "source_artifact_id",
                    "settle_date",
                    "provider_activity_id_sha256",
                    "provider_account_scope",
                    "value_basis",
                ):
                    if field in row:
                        record[field] = row[field]
                # Execution costs and source time granularity (#535): admitted
                # when the source states them, so a catalog fact is never
                # dropped here.  A ``None`` is no fact and adds no key.
                for field in (
                    "asset_category",
                    "close_price",
                    "commission",
                    "event_time",
                    "executed_time",
                    "expiry",
                    "fees_and_commission",
                    "listing_exchange",
                    "mark_price",
                    "multiplier",
                    "order_reference",
                    "fx_rate_to_base",
                    "put_call",
                    "strike",
                    "sub_category",
                    "symbol",
                    "timing_granularity",
                    "underlying_conid_sha256",
                ):
                    if row.get(field) is not None:
                        record[field] = row[field]
            if (
                source_fact == "positions"
                and position_observation is not None
                and source_id in position_observation.derived_record_ids
            ):
                # derived at the cutoff from a later snapshot: never an observed row
                record.update(
                    as_of_basis=row["as_of_basis"],
                    capture_date=row["capture_date"],
                    closure=row["closure"],
                    evidence_class=row["evidence_class"],
                    residual_reallocation_window_days=schwab.residual_window_days(row),
                    source_artifact_id=row["source_artifact_id"],
                    valuation_cutoff=row["as_of_date"],
                )
            elif source_fact == "positions" and position_observation is not None:
                record.update(
                    observed_at=row["observed_at"],
                    average_price=row["average_price"],
                    source_artifact_id=position_observation.artifact.artifact_id,
                )
                if position_observation.valuation_cutoff is not None:
                    record["valuation_cutoff"] = (
                        position_observation.valuation_cutoff.isoformat()
                    )
            if (
                source_fact == "flows"
                and record.get("flow_type") == "DEPOSIT_OR_WITHDRAWAL"
            ):
                amount = _observed_decimal(record.get("amount"), "flow amount")
                record["capital_disposition"] = (
                    "NON_CAPITAL" if amount == 0 else "EXTERNAL_CAPITAL"
                )
            margin_interest_posting = (
                provider_id == "schwab"
                and source_fact == "transactions"
                and str(row.get("kind") or "").strip().upper() == "MARGIN INTEREST"
            )
            if (
                mapping_status == "UNMAPPED"
                and "mapping_reason" not in record
                and (source_fact == "nav_observations" or margin_interest_posting)
            ):
                # Why a NAV point or a Schwab margin-interest posting has no strategy:
                # the reserve-window placement needs an explicit reason, never silence.
                record["mapping_reason"] = _point_unmapped_reason(
                    mapping_row, accounts, strategies, assignments
                )
            projections[target_fact].append(record)
            if margin_interest_posting:
                # A retained Schwab MARGIN INTEREST transaction is an actual
                # cash-posting financing observation.  It remains separate
                # from owner flows and retains its native signed amount,
                # economic dates and artifact/record lineage.
                projections["financing_cost_observations"].append(
                    {
                        **record,
                        "classification": "BROKER_DEBIT_INTEREST",
                        "included_in_nav": None,
                        "measurement_basis": "CASH_POSTING",
                        "native_source_record_id": row.get("source_record_id")
                        or source_id,
                        "record_id": f"schwab-financing-cost:{source_id}",
                        "source_amount": row.get("amount"),
                        "source_field": "amount",
                        "source_ordinal": row.get("source_ordinal"),
                        "source_record_id": source_id,
                        "source_section": "transactions",
                    }
                )
            if mapping_status == "UNMAPPED":
                exceptions.append(
                    {
                        "account_in_provenance": account_id in accounts,
                        "effective_date": day.isoformat() if day else None,
                        "fact_type": target_fact,
                        "provider_id": provider_id,
                        "record_id": record["record_id"],
                        "status": "UNMAPPED",
                        **(
                            {}
                            if record.get("mapping_reason", mapping_reason) is None
                            else {
                                "mapping_reason": record.get(
                                    "mapping_reason", mapping_reason
                                )
                            }
                        ),
                    }
                )

            if (
                provider_id == "schwab"
                and source_fact == "transactions"
                and row.get("kind") in _SCHWAB_FLOW_KINDS
            ):
                projections["flows"].append(
                    {
                        **record,
                        "flow_type": "EXTERNAL_PROVIDER_TRANSFER",
                        "mapping_basis": "INFERRED_PROVIDER_KIND",
                        "nav_recognition_date": record.get("effective_date")
                        or record.get("event_date"),
                        "record_id": f"schwab-flow:{source_id}",
                    }
                )
            elif provider_id == "schwab" and source_fact == "transactions":
                transfer: dict[str, Any] | None = current_journal_transfers.get(
                    source_id
                )
                if transfer is None and row.get("kind") == "Journaled Shares":
                    transfer = _schwab_share_transfer(row, rows)
                elif (
                    transfer is None
                    and row.get("kind") == "Journal"
                    and re.fullmatch(
                        r"JOURNAL (?:FRM|TO) \.\.\.\d+",
                        str(row.get("description") or ""),
                    )
                ):
                    transfer = {
                        "flow_type": "TRANSFER:INTERNAL:CASH",
                        "mapping_basis": "PROVIDER_CASH_JOURNAL",
                    }
                if transfer is not None:
                    projections["flows"].append(
                        {
                            **record,
                            **transfer,
                            "flow_type": transfer.get(
                                "flow_type", "EXTERNAL_PROVIDER_TRANSFER"
                            ),
                            "mapping_basis": transfer.get(
                                "mapping_basis", "PINNED_RETAINED_JOURNAL"
                            ),
                            "nav_recognition_date": record.get("effective_date")
                            or record.get("event_date"),
                            "record_id": f"schwab-flow:{source_id}",
                        }
                    )

    if provider_id == "matrixport" and fx_rates is not None:
        if manifest is None or root is None:
            raise ProviderLedgerError("matrixport FX facts require a manifest and root")
        flow_rows = _matrixport_flows(
            generation_id,
            manifest,
            catalog,
            root,
            accounts,
            fx_rates,
            financial_cutoff,
            exceptions,
        )
        projections["flows"].extend(flow_rows)
        for row in flow_rows:
            exceptions.append(
                {
                    "account_in_provenance": row["account_id"] in accounts,
                    "effective_date": row["event_date"],
                    "fact_type": "flows",
                    "provider_id": provider_id,
                    "record_id": row["record_id"],
                    "status": "UNMAPPED",
                }
            )

    if financial_cutoff is not None:
        for fact_type, rows in projections.items():
            retained = []
            for row in rows:
                observed = _row_day(row)
                if (
                    observed is None
                    or observed <= financial_cutoff
                    or (
                        fact_type == "positions"
                        and position_observation is not None
                        and row.get("source_record_id")
                        in position_observation.record_ids
                        # Selection checked the New York financial day; bind
                        # the unchanged native UTC row date here.
                        and observed == position_observation.observed_at.date()
                    )
                ):
                    retained.append(row)
                    continue
                exceptions.append(
                    {
                        "financial_cutoff": financial_cutoff.isoformat(),
                        "fact_type": fact_type,
                        "original_record_id": row.get("source_record_id")
                        or row.get("record_id"),
                        "original_source_date": observed.isoformat(),
                        "provider_id": provider_id,
                        "record_id": row.get("record_id"),
                        "source_record_id": row.get("source_record_id"),
                        "status": "OUTSIDE_FINANCIAL_CUTOFF",
                    }
                )
            projections[fact_type] = retained
    # Only a catalog that publishes its own daily rates (the IBKR one) is priced here.
    if catalog.get("fx_observations"):
        _attach_provider_conversion_evidence(
            projections, catalog, generation_id, provider_id
        )
    for rows in projections.values():
        rows.sort(
            key=lambda item: (
                str(item.get("as_of_date") or item.get("event_date") or ""),
                str(item["record_id"]),
            )
        )
        if len({str(item["record_id"]) for item in rows}) != len(rows):
            raise ProviderLedgerError(
                f"{provider_id} projected fact identifiers collide"
            )
    return dict(projections), exceptions


def _returns_within_financial_cutoff(
    rows: Sequence[Mapping[str, Any]],
    provider_id: str,
    financial_cutoff: date,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep dated provider returns from extending a staged capture past cutoff."""

    retained: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    for raw in rows:
        row = dict(raw)
        observed = _day(row.get("date"), "provider return date")
        if observed <= financial_cutoff:
            retained.append(row)
            continue
        findings.append(
            {
                "financial_cutoff": financial_cutoff.isoformat(),
                "fact_type": "provider_strategy_returns",
                "original_record_id": row.get("record_id")
                or f"{provider_id}:{row.get('strategy_id')}:{observed.isoformat()}",
                "original_source_date": observed.isoformat(),
                "provider_id": provider_id,
                "record_id": row.get("record_id")
                or f"{provider_id}:{row.get('strategy_id')}:{observed.isoformat()}",
                "source_record_id": row.get("record_id"),
                "status": "OUTSIDE_FINANCIAL_CUTOFF",
            }
        )
    return retained, findings


def _complete_schwab_security_transfer_values(
    flows: Sequence[dict[str, Any]],
    schwab_catalog: Mapping[str, Any],
    fidelity_catalog: Mapping[str, Any],
    fidelity_generation_id: str,
    required_account_ids: set[str],
    *,
    financial_cutoff: date | None = None,
) -> None:
    """Carry the recorded USD value across a unique, exact security delivery.

    The receiver's blank amount and both native records remain in the proof.
    This values the receipt; it does not infer prior contributed basis, move
    an event date, or classify the two accounts as one product perimeter.
    """
    receipts = _schwab_transactions_within_cutoff(
        _objects(schwab_catalog.get("transactions"), "Schwab transactions"),
        financial_cutoff,
    )
    deliveries = _objects(
        fidelity_catalog.get("corporate_actions"), "Fidelity corporate actions"
    )

    def key(
        row: Mapping[str, Any], *, delivery: bool
    ) -> tuple[str, str, Decimal] | None:
        if row.get("kind") != ("ASSET_TRANSFER" if delivery else "Security Transfer"):
            return None
        if not row.get("symbol") or row.get("quantity") is None:
            return None
        quantity = _decimal(row["quantity"], "security transfer quantity")
        if (delivery and quantity >= 0) or (not delivery and quantity <= 0):
            return None
        return (
            _day(row.get("event_date"), "security transfer date").isoformat(),
            _text(row.get("symbol"), "security transfer symbol"),
            quantity.copy_abs(),
        )

    receipt_index: dict[tuple[str, str, Decimal], list[dict[str, Any]]] = defaultdict(
        list
    )
    delivery_index: dict[tuple[str, str, Decimal], list[dict[str, Any]]] = defaultdict(
        list
    )
    for row in receipts:
        identity = key(row, delivery=False)
        if identity is not None:
            receipt_index[identity].append(row)
    for row in deliveries:
        identity = key(row, delivery=True)
        amount = row.get("amount")
        if (
            identity is not None
            and isinstance(amount, dict)
            and amount.get("currency") == "USD"
            and amount.get("status") == "AVAILABLE"
            and _decimal(amount.get("value"), "security delivery amount") < 0
        ):
            delivery_index[identity].append(row)
    native_by_id = {row["record_id"]: row for row in receipts}
    for flow in flows:
        amount = flow.get("amount")
        if (
            flow.get("provider_id") != "schwab"
            or flow.get("account_id") not in required_account_ids
            or not isinstance(amount, dict)
            or amount != {"currency": "USD", "status": "UNAVAILABLE", "value": None}
        ):
            continue
        native = native_by_id.get(flow.get("source_record_id"))
        if native is None:
            continue
        identity = key(native, delivery=False)
        if (
            identity is None
            or len(receipt_index[identity]) != 1
            or len(delivery_index.get(identity, [])) != 1
        ):
            continue
        if any(
            flow.get(field) != native.get(field)
            for field in ("account_id", "event_date", "quantity", "amount")
        ):
            raise ProviderLedgerError(
                "security receipt projection differs from native record"
            )
        delivery = delivery_index[identity][0]
        recorded_value = _decimal(
            delivery["amount"]["value"], "security delivery amount"
        )
        flow["recorded_amount"] = dict(amount)
        flow["amount"] = {
            "currency": "USD",
            "status": "AVAILABLE",
            "value": format(recorded_value.copy_negate(), "f"),
        }
        flow["transfer_valuation"] = {
            "basis": "RECORDED_OPPOSITE_SECURITY_TRANSFER_VALUE",
            "source_provider_id": "fidelity",
            "source_generation_id": fidelity_generation_id,
            "source_record_id": delivery["record_id"],
            "source_record_sha256": hashlib.sha256(
                canonical_json_bytes(delivery)
            ).hexdigest(),
            "receipt_record_sha256": hashlib.sha256(
                canonical_json_bytes(native)
            ).hexdigest(),
            "event_date": identity[0],
            "symbol": identity[1],
            "quantity": format(identity[2], "f"),
        }


def _schwab_share_transfer(
    row: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Value a provider share movement and identify its exact opposite leg."""
    transfer: dict[str, Any] = {
        "flow_type": "TRANSFER:INTERNAL:SECURITIES",
        "mapping_basis": "PROVIDER_SECURITY_MOVEMENT",
    }
    if row.get("quantity") is None or row.get("execution_price") is None:
        return transfer
    quantity = _decimal(row["quantity"], "Schwab transfer quantity")
    price = _decimal(row["execution_price"], "Schwab transfer price")
    transfer.update(
        amount={
            "currency": "USD",
            "status": "AVAILABLE",
            "value": str(quantity * price),
        },
        value_basis="EVENT_TIME_MARKET_VALUE",
    )
    matches = [
        other
        for other in rows
        if other.get("kind") == "Journaled Shares"
        and other.get("account_id") != row.get("account_id")
        and other.get("security_id") == row.get("security_id")
        and (other.get("effective_date") or other.get("event_date"))
        == (row.get("effective_date") or row.get("event_date"))
        and other.get("quantity") is not None
        and other.get("execution_price") is not None
        and _decimal(other["quantity"], "Schwab transfer quantity") == -quantity
        and _decimal(other["execution_price"], "Schwab transfer price") == price
    ]
    if len(matches) == 1 and row.get("security_id") and quantity != 0:
        transfer.update(
            flow_type="ACCOUNT_TRANSFER",
            mapping_basis="EXACT_OPPOSITE_PROVIDER_SECURITY_MOVEMENT",
            provider_activity_id_sha256=hashlib.sha256(
                canonical_json_bytes(
                    sorted((row["record_id"], matches[0]["record_id"]))
                )
            ).hexdigest(),
        )
    return transfer


def _schwab_native_journal_day(
    value: object, name: str, *, allow_restatement_suffix: bool = False
) -> date:
    """Reparse a native WCH date with the producer's accepted syntax."""

    text = _text(value, name)
    if allow_restatement_suffix:
        as_of_match = re.match(
            r"(\d{1,2}/\d{1,2}/\d{4}) as of (\d{1,2}/\d{1,2}/\d{4})$", text
        )
        if as_of_match:
            text = as_of_match.group(1)
    for pattern in ("%m/%d/%Y", "%Y-%m-%d"):
        prefix = text[:10]
        try:
            parsed = datetime.strptime(prefix, pattern).date()
        except ValueError:
            continue
        if text != prefix:
            raise ProviderLedgerError(
                f"{name} has trailing content after the date: {text!r}"
            )
        return parsed
    raise ProviderLedgerError(f"{name} is not a supported date")


def _schwab_native_journal_decimal(value: object, name: str) -> Decimal:
    """Reparse a native WCH amount with the producer's accepted syntax."""

    if value is None or (isinstance(value, str) and value.strip() in {"", "--", "N/A"}):
        raise ProviderLedgerError(f"{name} is missing")
    raw = str(value).strip().replace("$", "").replace(",", "")
    if raw.startswith("(") and raw.endswith(")"):
        raw = f"-{raw[1:-1]}"
    raw = raw.replace("%", "")
    try:
        parsed = Decimal(raw)
    except InvalidOperation as exc:
        raise ProviderLedgerError(f"{name} is not decimal") from exc
    if not parsed.is_finite():
        raise ProviderLedgerError(f"{name} must be finite")
    return parsed


def _schwab_current_journal_transfers(
    catalog: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    manifest: GenerationManifest | None,
) -> dict[str, dict[str, str]]:
    """Derive unique internal Journal pairs from catalog v3 native evidence."""

    if catalog.get("catalog_schema_version") != 3:
        return {}
    crosswalk = _object(
        catalog.get("journal_counterparty_crosswalk"),
        "Schwab current Journal crosswalk",
    )
    _strict(
        crosswalk,
        {"basis", "entries", "source_crosswalk_sha256"},
        "Schwab current Journal crosswalk",
    )
    if crosswalk["basis"] != "SELECTED_SOURCE_SPEC_CROSSWALK":
        raise ProviderLedgerError("Schwab current Journal crosswalk basis differs")
    crosswalk_hash = _text(
        crosswalk["source_crosswalk_sha256"],
        "Schwab current Journal crosswalk hash",
    )
    if re.fullmatch(r"[0-9a-f]{64}", crosswalk_hash) is None:
        raise ProviderLedgerError("Schwab current Journal crosswalk hash is invalid")
    suffix_to_account: dict[str, str] = {}
    for entry in _objects(
        crosswalk["entries"], "Schwab current Journal crosswalk entries"
    ):
        _strict(
            entry,
            {"account_id", "native_suffix"},
            "Schwab current Journal crosswalk entry",
        )
        suffix = _text(entry["native_suffix"], "Schwab current Journal suffix")
        account_id = _text(entry["account_id"], "Schwab current Journal account")
        if re.fullmatch(r"\d{3}", suffix) is None or suffix in suffix_to_account:
            raise ProviderLedgerError("Schwab current Journal crosswalk is ambiguous")
        suffix_to_account[suffix] = account_id
    account_currency: dict[str, str] = {}
    for account in _objects(catalog.get("accounts"), "Schwab current Journal accounts"):
        account_id = _text(account.get("account_id"), "Schwab current Journal account")
        currency = _text(
            account.get("base_currency"), "Schwab current Journal currency"
        )
        if account_id in account_currency:
            raise ProviderLedgerError("Schwab current Journal accounts are ambiguous")
        account_currency[account_id] = currency
    if set(account_currency) != set(suffix_to_account.values()):
        raise ProviderLedgerError("Schwab current Journal crosswalk scope differs")
    if manifest is None:
        raise ProviderLedgerError("current Journal source requires a Schwab manifest")
    artifacts = {artifact.artifact_id: artifact for artifact in manifest.artifacts}

    candidates: list[dict[str, Any]] = []
    record_ids: set[str] = set()
    for row in rows:
        if str(row.get("kind") or "").strip().upper() != "JOURNAL":
            continue
        evidence_value = row.get("journal_source_evidence")
        if evidence_value is None:
            if (
                _observed_decimal(row.get("amount"), "Schwab current Journal amount")
                is not None
            ):
                raise ProviderLedgerError("current Journal source evidence is missing")
            continue
        evidence = _object(evidence_value, "Schwab current Journal evidence")
        _strict(
            evidence,
            {
                "counterparty_account_id",
                "currency_basis",
                "direction",
                "native_row",
                "native_row_sha256",
                "recipient_basis",
                "source_artifact_id",
                "source_artifact_sha256",
            },
            "Schwab current Journal evidence",
        )
        source_artifact_id = _text(
            evidence["source_artifact_id"], "Schwab current Journal artifact id"
        )
        source_artifact_sha256 = _text(
            evidence["source_artifact_sha256"], "Schwab current Journal artifact hash"
        )
        artifact = artifacts.get(source_artifact_id)
        if artifact is None or artifact.sha256 != source_artifact_sha256:
            raise ProviderLedgerError("current Journal source artifact differs")
        native_row = _object(
            evidence["native_row"], "Schwab current Journal native row"
        )
        native_hash = _text(
            evidence["native_row_sha256"], "Schwab current Journal native row hash"
        )
        if native_hash != hashlib.sha256(canonical_json_bytes(native_row)).hexdigest():
            raise ProviderLedgerError("current Journal native row hash differs")
        if str(native_row.get("action") or "").strip().upper() != "JOURNAL":
            raise ProviderLedgerError("current Journal native action differs")
        description = str(native_row.get("description") or "").strip()
        if description != str(row.get("description") or "").strip():
            raise ProviderLedgerError("current Journal native description differs")
        event_date = _day(row.get("event_date"), "Schwab current Journal event date")
        if (
            _schwab_native_journal_day(
                native_row.get("transactionDate"),
                "Schwab current Journal transactionDate",
                allow_restatement_suffix=True,
            )
            != event_date
        ):
            raise ProviderLedgerError("current Journal native transaction date differs")
        raw_effective_date = native_row.get("effectiveDate")
        if raw_effective_date in {None, ""}:
            if row.get("effective_date") is not None:
                raise ProviderLedgerError(
                    "current Journal native effective date is absent"
                )
        else:
            effective_date = _day(
                row.get("effective_date"), "Schwab current Journal effective date"
            )
            if (
                _schwab_native_journal_day(
                    raw_effective_date, "Schwab current Journal effectiveDate"
                )
                != effective_date
            ):
                raise ProviderLedgerError(
                    "current Journal native effective date differs"
                )
        amount = _observed_decimal(row.get("amount"), "Schwab current Journal amount")
        if (
            amount is None
            or _schwab_native_journal_decimal(
                native_row.get("amount"), "Schwab native Journal amount"
            )
            != amount
        ):
            raise ProviderLedgerError("current Journal native amount differs")
        account_id = _text(row.get("account_id"), "Schwab current Journal account")
        amount_value = _object(row.get("amount"), "Schwab current Journal amount")
        if (
            account_currency.get(account_id) is None
            or amount_value.get("currency") != account_currency[account_id]
            or evidence["currency_basis"] != "SELECTED_ACCOUNT_BASE_CURRENCY"
        ):
            raise ProviderLedgerError("current Journal currency binding differs")
        direction = evidence["direction"]
        recipient_basis = evidence["recipient_basis"]
        counterparty = evidence["counterparty_account_id"]
        native_match = re.fullmatch(r"JOURNAL (TO|FRM) \.\.\.(\d{3})", description)
        expected_direction = native_match.group(1) if native_match is not None else None
        expected_counterparty = (
            suffix_to_account.get(native_match.group(2))
            if native_match is not None
            else None
        )
        expected_recipient_basis = (
            "NATIVE_JOURNAL_FRM"
            if expected_direction == "FRM"
            else "NATIVE_JOURNAL_TO"
            if expected_direction == "TO"
            else "IRA_REGULAR_CONTRIB"
            if description.upper() == "IRA REGULAR CONTRIB"
            else None
        )
        if (
            direction != expected_direction
            or counterparty != expected_counterparty
            or recipient_basis != expected_recipient_basis
        ):
            raise ProviderLedgerError("current Journal native semantics differ")
        record_id = _text(row.get("record_id"), "Schwab current Journal record id")
        if record_id in record_ids:
            raise ProviderLedgerError("current Journal record identity is ambiguous")
        record_ids.add(record_id)
        # A native receipt from outside the selected account perimeter is not
        # a missing internal pair. Preserve its existing external-flow route.
        if expected_recipient_basis is not None and not (
            expected_direction == "FRM" and expected_counterparty is None and amount > 0
        ):
            if (
                not isinstance(row.get("source_ordinal"), int)
                or row["source_ordinal"] < 1
            ):
                raise ProviderLedgerError("current Journal source ordinal is invalid")
            candidates.append(
                {
                    "account_id": account_id,
                    "amount": amount,
                    "currency": amount_value["currency"],
                    "day": _day(
                        row.get("effective_date") or row.get("event_date"),
                        "Schwab current Journal pairing date",
                    ),
                    "evidence": evidence,
                    "record_id": record_id,
                    "source_ordinal": row["source_ordinal"],
                }
            )

    transfers: dict[str, dict[str, str]] = {}
    used: set[str] = set()
    for outgoing in candidates:
        evidence = outgoing["evidence"]
        if evidence["direction"] != "TO":
            continue
        if outgoing["amount"] >= 0 or not isinstance(
            evidence["counterparty_account_id"], str
        ):
            raise ProviderLedgerError("current Journal outgoing evidence is invalid")
        matches = [
            incoming
            for incoming in candidates
            if incoming["account_id"] == evidence["counterparty_account_id"]
            and incoming["account_id"] != outgoing["account_id"]
            and incoming["amount"] == -outgoing["amount"]
            and incoming["currency"] == outgoing["currency"]
            and incoming["day"] == outgoing["day"]
            and (
                (
                    incoming["evidence"]["direction"] == "FRM"
                    and incoming["evidence"]["counterparty_account_id"]
                    == outgoing["account_id"]
                )
                or (
                    incoming["evidence"]["direction"] is None
                    and incoming["evidence"]["recipient_basis"] == "IRA_REGULAR_CONTRIB"
                )
            )
        ]
        if len(matches) != 1:
            raise ProviderLedgerError("current Journal recipient pairing is ambiguous")
        incoming = matches[0]
        if (
            incoming["amount"] <= 0
            or outgoing["record_id"] in used
            or incoming["record_id"] in used
        ):
            raise ProviderLedgerError("current Journal pair is not one-to-one")
        identities = [
            {
                "native_row_sha256": item["evidence"]["native_row_sha256"],
                "source_artifact_id": item["evidence"]["source_artifact_id"],
                "source_artifact_sha256": item["evidence"]["source_artifact_sha256"],
                "source_ordinal": item["source_ordinal"],
            }
            for item in (outgoing, incoming)
        ]
        activity_id = hashlib.sha256(
            canonical_json_bytes(
                {
                    "journal_counterparty_crosswalk_sha256": crosswalk_hash,
                    "native_rows": sorted(
                        identities,
                        key=lambda item: (
                            item["source_artifact_id"],
                            item["native_row_sha256"],
                        ),
                    ),
                }
            )
        ).hexdigest()
        for item in (outgoing, incoming):
            item_evidence = item["evidence"]
            transfers[item["record_id"]] = {
                "flow_type": "ACCOUNT_TRANSFER",
                "mapping_basis": "CURRENT_SOURCE_PAIRED_PROVIDER_JOURNAL",
                "provider_activity_id_sha256": activity_id,
                "source_artifact_id": item_evidence["source_artifact_id"],
                "source_artifact_sha256": item_evidence["source_artifact_sha256"],
                "source_classification": "PAIRED_INTERNAL_JOURNAL",
            }
            used.add(item["record_id"])
    if used != {item["record_id"] for item in candidates}:
        raise ProviderLedgerError("current Journal evidence is unpaired")
    return transfers


_CASH_TRANSACTION_KINDS: Final = frozenset(
    {
        # Schwab cash income/charge kinds — they change account NAV with no
        # offsetting position, so they can explain a NAV move. Trades,
        # reinvests, and security movements are NOT evidence.
        "BANK INTEREST",
        "CASH DIVIDEND",
        "CASH IN LIEU",
        "CREDIT INTEREST",
        "DIV ADJUSTMENT",
        "INTEREST ADJ",
        "JOURNAL",
        "MARGIN INTEREST",
        "MISC CASH ENTRY",
        "MONEYLINK ADJ",
        "NON-QUALIFIED DIV",
        "PR YR CASH DIV",
        "QUALIFIED DIVIDEND",
        "SERVICE FEE",
        "SPECIAL DIVIDEND",
        "SPECIAL NON QUAL DIV",
        "SPECIAL QUAL DIV",
    }
)


def _is_cash_activity(row: Mapping[str, Any]) -> bool:
    kind = str(row.get("kind") or "").strip().upper()
    return kind in _CASH_TRANSACTION_KINDS or kind.startswith("CASH_ACTIVITY:")


def _validate_nav_observation_value_bases(
    nav_observations: Sequence[Mapping[str, Any]],
    authoritative_provider_ids: set[str],
    provider_artifact_ids: Mapping[str, set[str]],
    provider_nav_source_artifact_ids: Mapping[str, set[str]],
) -> None:
    """Require an exact basis and manifest-bound source on authoritative NAV."""

    for row in nav_observations:
        provider_id = str(row.get("provider_id") or "")
        if provider_id not in authoritative_provider_ids:
            continue
        expected = _NAV_VALUE_BASIS_BY_PROVIDER.get(provider_id)
        if expected is None:
            raise ProviderLedgerError(
                "NAV_OBSERVATION_VALUE_BASIS_UNPROVEN: "
                f"{provider_id} has no source-proven controlled basis"
            )
        actual = row.get("value_basis")
        if not isinstance(actual, str) or not actual.strip():
            raise ProviderLedgerError(
                "NAV_OBSERVATION_VALUE_BASIS_MISSING: "
                f"{provider_id} row {row.get('record_id')} lacks value_basis"
            )
        if actual != expected:
            raise ProviderLedgerError(
                "NAV_OBSERVATION_VALUE_BASIS_INVALID: "
                f"{provider_id} row {row.get('record_id')} declares {actual!r}; "
                f"expected {expected!r}"
            )
        source_artifact_id = row.get("source_artifact_id")
        if not isinstance(source_artifact_id, str) or not source_artifact_id.strip():
            raise ProviderLedgerError(
                "NAV_OBSERVATION_SOURCE_ARTIFACT_MISSING: "
                f"{provider_id} row {row.get('record_id')} lacks source_artifact_id"
            )
        if source_artifact_id not in provider_artifact_ids.get(provider_id, set()):
            raise ProviderLedgerError(
                "NAV_OBSERVATION_SOURCE_ARTIFACT_UNKNOWN: "
                f"{provider_id} row {row.get('record_id')} references an artifact "
                "outside its verified generation manifest"
            )
        if source_artifact_id not in provider_nav_source_artifact_ids.get(
            provider_id, set()
        ):
            raise ProviderLedgerError(
                "NAV_OBSERVATION_SOURCE_ARTIFACT_UNAUTHORIZED: "
                f"{provider_id} row {row.get('record_id')} references a manifest "
                "artifact that is not an authorized NAV source"
            )


def _validate_nav_observation_moves(
    nav_observations: Sequence[Mapping[str, Any]],
    flows: Sequence[Mapping[str, Any]],
    transactions: Sequence[Mapping[str, Any]] = (),
) -> None:
    """Reject day-over-day NAV moves >10x that no same-day activity explains.

    The bound is intentionally narrow: it catches unit/double-conversion
    anomalies without second-guessing legitimate large flows. The explanatory
    evidence is ANY mapped same-day cash activity (flows or transactions —
    e.g. a Cash Dividend lifting a dust residual); only flows adjust returns,
    transactions only testify that the move is real.
    """
    activity_amounts: dict[tuple[str, str, str], Decimal] = defaultdict(Decimal)
    explanatory = [
        *(row for row in flows),
        *(row for row in transactions if _is_cash_activity(row)),
    ]
    for row in explanatory:
        if row.get("mapping_status") != "MAPPED":
            continue
        raw_amount = row.get("amount")
        if raw_amount is None or (
            isinstance(raw_amount, str) and not raw_amount.strip()
        ):
            continue
        amount = _observed_decimal(raw_amount, "activity amount")
        if amount is None:
            continue
        key = (
            str(row["provider_id"]),
            str(row["account_id"]),
            str(
                row.get("nav_recognition_date")
                or row.get("event_date")
                or row.get("as_of_date")
                or ""
            ),
        )
        activity_amounts[key] += abs(amount)
    by_account: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in nav_observations:
        if row.get("mapping_status") != "MAPPED":
            continue
        by_account[(str(row["provider_id"]), str(row["account_id"]))].append(row)
    for (provider_id, account_id), rows in by_account.items():
        ordered = sorted(rows, key=lambda item: str(item["as_of_date"]))
        for previous, current in zip(ordered, ordered[1:]):
            prior_nav = _observed_decimal(previous.get("nav"), "prior NAV")
            ending_nav = _observed_decimal(current.get("nav"), "ending NAV")
            if prior_nav is None or ending_nav is None or prior_nav <= 0:
                continue
            if ending_nav > prior_nav * Decimal(
                "10"
            ) or ending_nav < prior_nav / Decimal("10"):
                day = str(current["as_of_date"])
                activity_total = activity_amounts.get((provider_id, account_id, day))
                if activity_total is None:
                    raise ProviderLedgerError(
                        "NAV_OBSERVATION_EXCESSIVE_MOVE_WITHOUT_FLOW: "
                        f"{provider_id}/{account_id} moved from {prior_nav} to "
                        f"{ending_nav} on {day} without a matching flow"
                    )
                # Activity exempts the move only if its magnitude can explain
                # it: a $1 transfer must not whitewash a unit/conversion
                # error that coincides with it.
                if abs(ending_nav - prior_nav) > activity_total * Decimal("2"):
                    raise ProviderLedgerError(
                        "NAV_OBSERVATION_EXCESSIVE_MOVE_BEYOND_FLOW: "
                        f"{provider_id}/{account_id} moved from {prior_nav} to "
                        f"{ending_nav} on {day} but same-day activity totals "
                        f"{activity_total}"
                    )


def _csv_rows(
    path: Path, expected_hash: object, name: str
) -> tuple[list[dict[str, str]], SourceArtifact]:
    """Hash-verify then parse the SAME bytes — never reopen after hashing."""
    if path.is_symlink() or not path.is_file():
        raise ProviderLedgerError(f"{name} must be a regular file")
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ProviderLedgerError(f"{name} is not readable") from exc
    digest = hashlib.sha256(content).hexdigest()
    if digest != _text(expected_hash, f"{name}.sha256"):
        raise ProviderLedgerError(f"{name} hash differs")
    size = len(content)
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ProviderLedgerError(f"{name} is not readable UTF-8 CSV") from exc
    reader = csv.DictReader(io.StringIO(text, newline=""))
    required = {"series_id", "date", "return", "evidence_layer"}
    if not required.issubset(reader.fieldnames or ()):
        raise ProviderLedgerError(f"{name} lacks required columns")
    rows = []
    for row in reader:
        if None in row or any(value is None for value in row.values()):
            raise ProviderLedgerError(f"{name} contains a malformed row")
        rows.append({str(key): str(value) for key, value in row.items()})
    artifact = SourceArtifact(
        artifact_id="portfolio/strategy-returns.csv",
        sha256=digest,
        size_bytes=size,
        as_of_date=max(_day(item["date"], "strategy return date") for item in rows),
        schema_name="portfolio-strategy-returns",
        schema_version="3",
    )
    return rows, artifact


def _strategy_inputs(
    value: object,
    provenance: Mapping[str, Any],
    as_of: date,
    strategy_provider_map: Mapping[str, Any],
    *,
    financial_cutoffs: Mapping[str, date] | None = None,
    cutoff_findings: list[dict[str, Any]] | None = None,
) -> tuple[
    list[dict[str, Any]], list[dict[str, Any]], tuple[SourceArtifact, SourceArtifact]
]:
    ref = _object(value, "strategy_inputs")
    expected = {
        "returns_path",
        "returns_sha256",
        "strategy_evidence_path",
        "strategy_evidence_sha256",
    }
    if set(ref) != expected:
        raise ProviderLedgerError("strategy_inputs keys differ")
    returns_path = Path(_text(ref["returns_path"], "returns_path")).resolve()
    rows, returns_artifact = _csv_rows(
        returns_path, ref["returns_sha256"], "strategy returns"
    )
    evidence_path = Path(
        _text(ref["strategy_evidence_path"], "strategy_evidence_path")
    ).resolve()
    evidence, evidence_hash, evidence_size = _verified_json(
        evidence_path, ref["strategy_evidence_sha256"], "strategy evidence"
    )
    evidence_rows = _objects(evidence.get("strategies"), "strategy evidence.strategies")
    strategies = {
        _text(item.get("strategy_id"), "strategy_id"): _text(
            item.get("name"), "strategy.name"
        )
        for item in _objects(provenance.get("strategies"), "strategies")
    }
    names = {name: strategy_id for strategy_id, name in strategies.items()}
    if not set(strategy_provider_map) <= set(strategies):
        raise ProviderLedgerError("strategy_provider_map contains an unknown strategy")
    provider_policies: dict[str, tuple[str, EvidenceLayer | None]] = {}
    for policy_strategy_id, raw_policy in strategy_provider_map.items():
        if isinstance(raw_policy, str):
            provider_policies[policy_strategy_id] = (
                _text(raw_policy, f"strategy_provider_map.{policy_strategy_id}"),
                None,
            )
            continue
        policy = _object(raw_policy, f"strategy_provider_map.{policy_strategy_id}")
        if set(policy) != {"evidence_layer", "provider_id"}:
            raise ProviderLedgerError(
                f"strategy_provider_map.{policy_strategy_id} policy keys differ"
            )
        provider_policies[policy_strategy_id] = (
            _text(
                policy["provider_id"],
                f"strategy_provider_map.{policy_strategy_id}",
            ),
            EvidenceLayer(
                _text(
                    policy["evidence_layer"],
                    f"strategy_provider_map.{policy_strategy_id}.evidence_layer",
                )
            ),
        )
    normalized: list[dict[str, Any]] = []
    selected_identity_rows: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for row in rows:
        strategy_id = names.get(row["series_id"])
        if strategy_id is None:
            raise ProviderLedgerError("strategy returns contain an unknown series")
        day = _day(row["date"], "strategy return date")
        provider_id, layer_override = provider_policies[strategy_id]
        source_layer = EvidenceLayer(row["evidence_layer"])
        layer = layer_override or source_layer
        if day > as_of and not (
            financial_cutoffs is not None and layer is EvidenceLayer.ACCOUNT_LIVE
        ):
            raise ProviderLedgerError("strategy return is newer than the ledger")
        identity = (strategy_id, day.isoformat(), layer.value)
        if identity in seen:
            raise ProviderLedgerError("strategy return identity is duplicated")
        seen.add(identity)
        normalized.append(
            {
                "cost": row.get("cost") or None,
                "date": day.isoformat(),
                "evidence_layer": layer.value,
                "return": format(_decimal(row["return"], "strategy return"), "f"),
                "return_basis": row.get("return_basis") or "NET",
                "return_type": row.get("return_type") or "TOTAL",
                "provider_id": provider_id,
                "strategy_id": strategy_id,
                "strategy_name": row["series_id"],
                **(
                    {
                        "component_account_ids": sorted(
                            {
                                _text(
                                    assignment.get("account_id"),
                                    "assignment.account_id",
                                )
                                for assignment in _objects(
                                    provenance.get("assignments"), "assignments"
                                )
                                if assignment.get("mapping_status") == "MAPPED"
                                and assignment.get("strategy_id") == strategy_id
                                and (
                                    assignment.get("effective_start") in {None, ""}
                                    or _day(
                                        assignment.get("effective_start"),
                                        "assignment.effective_start",
                                    )
                                    <= day
                                )
                                and (
                                    assignment.get("effective_end") in {None, ""}
                                    or day
                                    <= _day(
                                        assignment.get("effective_end"),
                                        "assignment.effective_end",
                                    )
                                )
                            }
                        )
                    }
                    if layer is EvidenceLayer.ACCOUNT_LIVE
                    else {}
                ),
            }
        )
        selected_identity_rows.append(
            {
                "date": day.isoformat(),
                "evidence_layer": source_layer.value,
                "provider_id": provider_id,
                "return": format(_decimal(row["return"], "strategy return"), "f"),
                "strategy_id": strategy_id,
            }
        )
        if layer is EvidenceLayer.ACCOUNT_LIVE and not normalized[-1].get(
            "component_account_ids"
        ):
            raise ProviderLedgerError(
                "ACCOUNT_LIVE strategy return lacks an effective account assignment: "
                f"strategy={normalized[-1]['strategy_id']} "
                f"date={normalized[-1]['date']}"
            )
    evidence_ids = {
        _text(item.get("strategy_id"), "strategy evidence strategy_id")
        for item in evidence_rows
    }
    if not evidence_ids <= set(strategies):
        raise ProviderLedgerError("strategy evidence contains an unknown strategy")
    _validate_selected_strategy_evidence(selected_identity_rows, evidence_rows)
    if financial_cutoffs is not None:
        retained = []
        for row in normalized:
            cutoff = min(as_of, financial_cutoffs[str(row["provider_id"])])
            day = _day(row["date"], "strategy return date")
            if row["evidence_layer"] == "ACCOUNT_LIVE" and day > cutoff:
                _excluded_source_row(
                    cutoff_findings,
                    str(row["provider_id"]),
                    "strategy_returns",
                    returns_artifact.artifact_id,
                    row,
                    day,
                    cutoff,
                )
            else:
                retained.append(row)
        normalized = retained
    evidence_artifact = SourceArtifact(
        artifact_id="portfolio/strategy-provider-evidence.json",
        sha256=evidence_hash,
        size_bytes=evidence_size,
        as_of_date=_day(evidence.get("as_of_date"), "strategy evidence as_of_date"),
        schema_name="portfolio-strategy-provider-evidence",
        schema_version="1",
    )
    return normalized, evidence_rows, (returns_artifact, evidence_artifact)


def _validate_selected_strategy_evidence(
    rows: Sequence[Mapping[str, Any]],
    evidence_rows: Sequence[Mapping[str, Any]],
) -> None:
    """Bind source receipts to the exact selected daily return observations."""

    for evidence in evidence_rows:
        account = evidence.get("account")
        if not isinstance(account, Mapping):
            continue
        receipt = account.get("epoch_hpr_receipt")
        if not isinstance(receipt, Mapping):
            continue
        if receipt.get("daily_return_series_schema") != "ordered-date-return/1":
            raise ProviderLedgerError(
                "selected returns differ from strategy evidence: receipt schema differs"
            )
        strategy_id = _text(
            evidence.get("strategy_id"), "strategy evidence strategy_id"
        )
        provider_id = _text(
            evidence.get("provider_id"), "strategy evidence provider_id"
        )
        evidence_layer = _text(
            evidence.get("evidence_layer"), "strategy evidence evidence_layer"
        )
        selected = sorted(
            (
                {
                    "date": _day(row.get("date"), "strategy return date").isoformat(),
                    "return": format(
                        _decimal(row.get("return"), "strategy return"), "f"
                    ),
                }
                for row in rows
                if row.get("strategy_id") == strategy_id
                and row.get("provider_id") == provider_id
                and row.get("evidence_layer") == evidence_layer
            ),
            key=lambda item: item["date"],
        )
        expected_count = receipt.get("daily_return_observations")
        expected_start = receipt.get("observed_start")
        expected_end = receipt.get("observed_end")
        expected_sha256 = receipt.get("daily_return_series_sha256")
        actual_sha256 = hashlib.sha256(canonical_json_bytes(selected)).hexdigest()
        if (
            not selected
            or expected_count != len(selected)
            or expected_start != selected[0]["date"]
            or expected_end != selected[-1]["date"]
            or expected_sha256 != actual_sha256
        ):
            raise ProviderLedgerError(
                "selected returns differ from strategy evidence: daily path identity differs"
            )


def _observed_bounds(rows: Sequence[Mapping[str, Any]]) -> tuple[date, date]:
    if any(row.get("measurement_basis") is not None for row in rows):
        return _row_bounds(rows)
    days = [day for row in rows if (day := _row_day(row)) is not None]
    if not days:
        raise ProviderLedgerError("admitted provider fact lacks an effective date")
    return min(days), max(days)


def _catalog_decimal_context(function: Callable[..., Any]) -> Callable[..., Any]:
    """Run provider-ledger catalog arithmetic under its fixed Decimal context."""

    @wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        with localcontext() as context:
            context.prec = 28
            context.rounding = ROUND_HALF_EVEN
            return function(*args, **kwargs)

    return wrapped


_EXACT_TIMESTAMP_FLOW_TIMING: Final = "EXACT_TIMESTAMP_BEGINNING_OF_SUBPERIOD"
_FUNDED_MEMBERSHIP: Final = "FUNDED_MEMBERSHIP"
_OMITTED_STRATEGY_LINK_REASONS: Final = frozenset(
    {ZERO_CAPITAL_RETURN_UNDEFINED, NEGATIVE_CAPITAL_BASE}
)
PerformanceMembership = Mapping[
    tuple[str, str], Sequence[tuple[date, date | None, str]]
]


class _MemberEpoch(NamedTuple):
    """One account's funded run in one strategy, opened per R1."""

    provider_id: str
    account_id: str
    strategy_id: str
    opening: OpeningPoint
    last_day: date
    observations: dict[date, Decimal]
    record_ids: dict[date, str]
    unavailable_days: frozenset[date]
    legs: tuple[FlowLeg, ...]


def _return_leg(
    *,
    amount: Decimal,
    internal: bool,
    event_day: date,
    recognition_day: date,
    timing: str,
    record_id: object = None,
    economic_day: date | None = None,
) -> FlowLeg:
    """Express one admitted capital movement for the shared return engine."""

    direction = "IN" if amount > 0 else "OUT"
    try:
        return FlowLeg(
            amount=amount,
            flow_class=f"{'INTERNAL' if internal else 'EXTERNAL'}_{direction}",
            event_date=event_day,
            nav_recognition_date=recognition_day,
            timing=timing,
            economic_date=economic_day,
            source_record_ids=(
                (record_id,) if isinstance(record_id, str) and record_id else ()
            ),
        )
    except ReturnsError as exc:
        raise ProviderLedgerError(f"account return flow is invalid: {exc}") from exc


def _census_performance_membership(
    assignments: Mapping[str, Sequence[Mapping[str, Any]]],
    financial_contract: Mapping[str, Any],
    account_providers: Mapping[str, str],
    strategy_ids: set[str],
) -> tuple[
    dict[tuple[str, str], tuple[tuple[date, date | None, str], ...]],
    list[dict[str, Any]],
]:
    """Bind each mapped account epoch to its current-census membership status.

    The census names accounts only by redacted sleeve alias, so a provenance
    assignment is matched on its exact provider, strategy and effective
    interval.  Every mapped required-strategy epoch must match census rows of
    exactly one status; otherwise the performance perimeter is unknown and the
    ledger fails closed.  Only ``FUNDED_MEMBERSHIP`` epochs
    carry performance (R2); an ``ASSIGNMENT_ONLY`` epoch keeps its NAV mapping
    for capital but never enters a strategy return.
    """

    census = _object(financial_contract.get("current_census"), "current census")
    census_statuses: dict[tuple[str, str, str | None, str | None], list[str]] = (
        defaultdict(list)
    )
    for sleeve in _objects(census.get("account_sleeves"), "census account_sleeves"):
        provider = _text(sleeve.get("provider_id"), "census sleeve provider_id")
        for item in _objects(sleeve.get("assignments"), "census sleeve assignments"):
            census_statuses[
                (
                    provider.upper(),
                    _text(item.get("strategy_id"), "census assignment strategy_id"),
                    item.get("effective_start"),
                    item.get("effective_end"),
                )
            ].append(_text(item.get("status"), "census assignment status"))
    provenance_rows: dict[
        tuple[str, str, str | None, str | None], list[tuple[str, str]]
    ] = defaultdict(list)
    for account_id, account_assignments in sorted(assignments.items()):
        account_provider = account_providers.get(account_id)
        if account_provider is None:
            continue
        for assignment in account_assignments:
            strategy_id = assignment.get("strategy_id")
            if (
                assignment.get("mapping_status") != "MAPPED"
                or strategy_id not in strategy_ids
            ):
                continue
            provenance_rows[
                (
                    account_provider.upper(),
                    str(strategy_id),
                    assignment.get("effective_start") or None,
                    assignment.get("effective_end") or None,
                )
            ].append((account_id, str(strategy_id)))
    membership: dict[tuple[str, str], list[tuple[date, date | None, str]]] = (
        defaultdict(list)
    )
    disclosures: list[dict[str, Any]] = []
    for signature, rows in sorted(
        provenance_rows.items(), key=lambda item: str(item[0])
    ):
        statuses = census_statuses.get(signature, [])
        if not statuses:
            raise ProviderLedgerError(
                "mapped strategy epoch lacks a current-census membership"
            )
        if len(set(statuses)) != 1:
            raise ProviderLedgerError(
                "mapped strategy epoch has an ambiguous current-census membership"
            )
        _provider, strategy_id, raw_start, raw_end = signature
        start = _day(raw_start, "mapped assignment effective_start")
        end = (
            None
            if raw_end is None
            else _day(raw_end, "mapped assignment effective_end")
        )
        for account_id, _strategy in rows:
            membership[(account_id, strategy_id)].append((start, end, statuses[0]))
            if statuses[0] != _FUNDED_MEMBERSHIP:
                disclosures.append(
                    {
                        "account_id": account_id,
                        "census_status": statuses[0],
                        "effective_end": raw_end,
                        "effective_start": raw_start,
                        "performance_effect": "EXCLUDED_FROM_STRATEGY_RETURNS",
                        "strategy_id": strategy_id,
                    }
                )
    return (
        {key: tuple(sorted(value, key=str)) for key, value in membership.items()},
        sorted(disclosures, key=lambda row: (row["account_id"], row["strategy_id"])),
    )


def _unobserved_flow_recognitions(
    nav_rows: Sequence[Mapping[str, Any]],
    flow_rows: Sequence[Mapping[str, Any]],
    authoritative_provider_ids: set[str],
) -> list[str]:
    """Name mapped capital flows recognized on a date without an account NAV.

    The return engine books such a flow in the sub-period ending at the next
    observation; the identities are published so the placement is visible.
    """

    observed = {
        (
            str(row.get("provider_id")),
            str(row.get("account_id")),
            str(row.get("as_of_date")),
        )
        for row in nav_rows
    }
    names: list[str] = []
    for row in flow_rows:
        provider_id = str(row.get("provider_id") or "")
        if (
            row.get("mapping_status") != "MAPPED"
            or provider_id not in authoritative_provider_ids
            or row.get("capital_disposition") == "NON_CAPITAL"
        ):
            continue
        day = str(row.get("nav_recognition_date") or row.get("event_date") or "")
        if day and (provider_id, str(row.get("account_id")), day) not in observed:
            names.append(str(row.get("record_id") or f"{provider_id}:{day}"))
    return sorted(names)


def _strategy_path_links(
    members: Sequence[_MemberEpoch],
) -> tuple[list[SubperiodLink], frozenset[date]]:
    """Link one strategy's summed member values through ``returns.link_epoch``.

    A member enters as an end-of-day transfer of its opening value and leaves
    as a beginning-of-day transfer of its last value, so the linked factor of
    every sub-period is ``(sum V_end - F_eod) / (sum V_begin + F_bod)``.  A date
    on which an active member's value is unavailable is not a strategy
    observation; the omitted days are returned with the links.
    """

    unavailable = frozenset(
        day for member in members for day in member.unavailable_days
    )
    series: dict[date, Decimal] = {}
    for day in sorted({day for member in members for day in member.observations}):
        if day in unavailable:
            continue
        values: list[Decimal] = []
        for member in members:
            if not member.opening.as_of <= day <= member.last_day:
                continue
            value = member.observations.get(day)
            if value is None:
                raise ProviderLedgerError(
                    "strategy member accounts do not share NAV observation dates"
                )
            values.append(value)
        series[day] = values[0] if len(values) == 1 else sum(values[1:], values[0])
    if not series:
        return [], unavailable
    first_day = min(series)
    legs: list[FlowLeg] = [leg for member in members for leg in member.legs]
    for member in members:
        included = [
            day for day in series if member.opening.as_of <= day <= member.last_day
        ]
        if member.opening.as_of > first_day:
            legs.append(
                _return_leg(
                    amount=member.opening.value,
                    internal=True,
                    event_day=member.opening.as_of,
                    recognition_day=member.opening.as_of,
                    timing=DATE_ONLY,
                )
            )
        later = [day for day in series if included and day > included[-1]]
        exit_value = member.observations[included[-1]] if included else Decimal(0)
        if later and exit_value != 0:
            legs.append(
                _return_leg(
                    amount=-exit_value,
                    internal=True,
                    event_day=later[0],
                    recognition_day=later[0],
                    timing=EXACT_TIMESTAMP,
                )
            )
    links: list[SubperiodLink] = []
    opening = OpeningPoint(first_day, series[first_day], members[0].opening.basis)
    while True:
        remaining = {
            day: value for day, value in series.items() if day >= opening.as_of
        }
        period_legs = [leg for leg in legs if leg.nav_recognition_date > opening.as_of]
        epoch = link_epoch(remaining, period_legs, opening, close_on_zero_capital=False)
        if epoch.rejected_legs:
            # A member flow recognized after the strategy's last valued date
            # would leave the money identity incomplete.
            raise ProviderLedgerError("flow-adjusted account return is invalid")
        if epoch.status == AVAILABLE:
            links.extend(epoch.links)
            break
        if epoch.reason == NO_SUBPERIOD_AFTER_OPENING:
            break
        if (
            epoch.reason not in _OMITTED_STRATEGY_LINK_REASONS
            or epoch.failed_subperiod is None
        ):
            raise ProviderLedgerError("flow-adjusted account return is invalid")
        # An unavailable epoch keeps the sub-periods linked before the failure;
        # each is a valid daily return, only the epoch index is withheld.
        links.extend(epoch.links)
        _failed_start, failed_end = epoch.failed_subperiod
        # R3: capital cannot appear without a flow.  The undefined sub-period
        # is omitted and the path re-opens at the next positive value.
        reopened = opening_point(
            {day: value for day, value in series.items() if day >= failed_end},
            failed_end,
        )
        if reopened is None:
            break
        opening = reopened
    return links, unavailable


def _membership_segments(
    run_days: Sequence[date],
    intervals: Sequence[tuple[date, date | None, str]],
) -> list[tuple[list[date], str]]:
    """Split one same-strategy NAV run at its census membership boundaries.

    A status transition that keeps the same strategy leaves no single census
    interval covering the whole contiguous run.  The run is split where the
    covering status changes, so only the non-performance epoch is excluded
    instead of the whole run failing.  A day no census interval covers, or a
    day two statuses cover, still fails closed.
    """

    segments: list[tuple[list[date], str]] = []
    start = 0
    current: str | None = None
    for index, day in enumerate(run_days):
        covering = {
            status
            for interval_start, interval_end, status in intervals
            if interval_start <= day and (interval_end is None or day <= interval_end)
        }
        if len(covering) != 1:
            raise ProviderLedgerError(
                "mapped NAV run lacks exactly one census membership"
            )
        status = covering.pop()
        if current is None:
            current = status
        elif status != current:
            segments.append((list(run_days[start:index]), current))
            start = index
            current = status
    if current is not None:
        segments.append((list(run_days[start:]), current))
    return segments


@_catalog_decimal_context
def _broker_strategy_returns(
    nav_rows: Sequence[Mapping[str, Any]],
    flow_rows: Sequence[Mapping[str, Any]],
    authoritative_provider_ids: set[str],
    *,
    capital_anchors: Sequence[Mapping[str, Any]] = (),
    declared_nav_gap_dates_by_provider: Mapping[str, frozenset[date]] | None = None,
    performance_membership: PerformanceMembership | None = None,
) -> list[dict[str, Any]]:
    """Recompute account-live strategy returns from admitted broker NAV.

    Each strategy's daily path links the summed values of its funded member
    accounts through ``quant_engine.portfolio_ledger.returns``:

    * R1: a member epoch opens at the last observation before its first
      funded date when that value is positive, otherwise at its first positive
      funded observation.  A Quantbase epoch opens at its opening capital
      anchor, the first capital-reconciled NAV.
    * R2: with ``performance_membership`` only census ``FUNDED_MEMBERSHIP``
      epochs enter; an assignment-only epoch never carries a return.  A
      same-strategy status transition splits the run at its membership
      boundary, so only the non-performance epoch is excluded.
    * Date-only flows leave the ending value of the sub-period that ends at
      their NAV recognition date (or the next observation after it).
      Exact-timestamp Quantbase allocations join its beginning capital.
    * Members enter and leave as transfers at their boundaries, so value that
      appears on a member's zero capital is strategy return, not a weight.
    * R3: a strategy sub-period with no capital and a non-zero result is
      undefined and omitted; the path re-opens at the next positive value.
      Sub-periods across a declared NAV gap are not daily returns.
    """

    declared_gaps = declared_nav_gap_dates_by_provider or {}
    internal_accounts_by_activity: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in flow_rows:
        if not str(row.get("flow_type") or "").startswith("TRANSFER:INTERNAL"):
            continue
        activity_id = row.get("provider_activity_id_sha256")
        if not isinstance(activity_id, str) or not activity_id:
            continue
        account_id = str(row.get("account_id") or "")
        if account_id:
            internal_accounts_by_activity[
                (str(row.get("provider_id") or ""), activity_id)
            ].add(account_id)
    legs_by_account: dict[tuple[str, str], list[FlowLeg]] = defaultdict(list)
    flow_timing_by_provider: dict[str, set[str]] = defaultdict(set)
    for row in flow_rows:
        if row.get("mapping_status") != "MAPPED":
            continue
        provider_id = str(row["provider_id"])
        if provider_id not in authoritative_provider_ids:
            continue
        if (
            provider_id == "ibkr"
            and row.get("provider_account_scope") != "STATEMENT_ACCOUNT"
        ):
            raise ProviderLedgerError("IBKR flow lacks STATEMENT_ACCOUNT scope")
        account_id = str(row["account_id"])
        recognition_day = row.get("nav_recognition_date")
        day = str(recognition_day or row.get("event_date") or "")
        if not day:
            continue
        flow_timing_by_provider[provider_id].add(
            "PROVIDER_NAV_RECOGNITION_DATE"
            if recognition_day is not None
            else "DATE_ONLY_END_OF_DAY"
        )
        raw_amount = row.get("amount")
        amount_missing = raw_amount is None or (
            isinstance(raw_amount, str) and not raw_amount.strip()
        )
        amount = (
            None if amount_missing else _observed_decimal(raw_amount, "flow amount")
        )
        if row.get("capital_disposition") == "NON_CAPITAL":
            if (
                row.get("flow_type") != "DEPOSIT_OR_WITHDRAWAL"
                or amount_missing
                or amount != 0
            ):
                raise ProviderLedgerError("non-capital flow declaration is invalid")
            continue
        if amount_missing:
            raise ProviderLedgerError("mapped flow amount is missing")
        if amount is None:
            activity_id = row.get("provider_activity_id_sha256")
            if str(row.get("flow_type") or "").startswith("TRANSFER:INTERNAL"):
                if (
                    isinstance(activity_id, str)
                    and len(
                        internal_accounts_by_activity.get(
                            (provider_id, activity_id), set()
                        )
                    )
                    > 1
                ):
                    raise ProviderLedgerError(
                        "unresolved cross-account internal transfer amount"
                    )
                # A one-sided/unpaired internal FX row has no usable USD
                # amount. It is retained as evidence but cannot be imputed as
                # either external capital or a zero-valued cash movement.
                continue
            raise ProviderLedgerError("mapped flow amount is unavailable")
        if amount == 0:
            continue
        recognition = _day(day, "flow NAV recognition date")
        # A date-only flow is placed by the NAV that proves it.  Its own cash
        # date stays on the flow fact: a provider may post cash after the NAV
        # has already recognized it.
        legs_by_account[(provider_id, account_id)].append(
            _return_leg(
                amount=amount,
                internal=str(row.get("flow_type") or "").startswith(
                    "TRANSFER:INTERNAL"
                ),
                event_day=recognition,
                recognition_day=recognition,
                timing=DATE_ONLY,
                record_id=row.get("record_id"),
            )
        )

    by_account: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in nav_rows:
        provider_id = str(row["provider_id"])
        if provider_id not in authoritative_provider_ids:
            continue
        by_account[(provider_id, str(row["account_id"]))].append(row)

    quantbase_anchor_strategies: dict[tuple[str, str, str], str] = {}
    quantbase_openings: dict[tuple[str, str], date] = {}
    quantbase_allocation_accounts: set[tuple[str, str]] = set()
    seen_quantbase_anchor_ids: set[str] = set()
    for row in capital_anchors:
        if row.get("provider_id") != "quantbase":
            continue
        if "quantbase" not in authoritative_provider_ids:
            continue
        record_id = _text(row.get("record_id"), "quantbase capital anchor record_id")
        if record_id in seen_quantbase_anchor_ids:
            raise ProviderLedgerError("duplicate quantbase capital anchor record_id")
        seen_quantbase_anchor_ids.add(record_id)
        account_id = _text(row.get("account_id"), "quantbase capital anchor account_id")
        strategy_id = _text(
            row.get("strategy_id"), "quantbase capital anchor strategy_id"
        )
        if (
            row.get("mapping_status") != "MAPPED"
            or row.get("evidence_layer") != "ACCOUNT_LIVE"
            or row.get("mapping_basis") != "RECONCILED_PROVIDER_STRATEGY_CAPITAL"
        ):
            raise ProviderLedgerError("quantbase capital anchor mapping is unavailable")
        event_day = _day(row.get("event_date"), "quantbase capital anchor event_date")
        recognition_day = _day(
            row.get("nav_recognition_date"),
            "quantbase capital anchor nav_recognition_date",
        )
        if recognition_day < event_day:
            raise ProviderLedgerError(
                "quantbase capital anchor recognition precedes economic event"
            )
        anchor_amount = _object(row.get("amount"), "quantbase capital anchor amount")
        if (
            set(anchor_amount) != {"currency", "status", "value"}
            or anchor_amount.get("currency") != "USD"
        ):
            raise ProviderLedgerError("quantbase capital anchor amount is invalid")
        amount_value = _observed_decimal(
            anchor_amount, "quantbase capital anchor amount"
        )
        if amount_value is None or amount_value <= 0:
            raise ProviderLedgerError("quantbase capital anchor amount is invalid")
        capital_type = row.get("capital_type")
        if capital_type not in {
            "OPENING_CAPITAL_ANCHOR",
            "STRATEGY_CAPITAL_ALLOCATION",
        }:
            raise ProviderLedgerError("quantbase capital anchor type is invalid")
        anchor_key = ("quantbase", account_id, recognition_day.isoformat())
        previous_strategy = quantbase_anchor_strategies.setdefault(
            anchor_key, strategy_id
        )
        if previous_strategy != strategy_id:
            raise ProviderLedgerError(
                "quantbase capital anchors conflict at NAV recognition date"
            )
        if capital_type == "OPENING_CAPITAL_ANCHOR":
            if (account_id, strategy_id) in quantbase_openings:
                raise ProviderLedgerError("duplicate quantbase opening capital anchor")
            quantbase_openings[(account_id, strategy_id)] = recognition_day
        else:
            quantbase_allocation_accounts.add((account_id, strategy_id))
            raw_fill = row.get("economic_fill_timestamp")
            if raw_fill in {None, ""}:
                raise ProviderLedgerError(
                    "quantbase capital allocation lacks its economic fill timestamp"
                )
            fill_day = datetime.fromisoformat(
                _utc_timestamp(
                    raw_fill, "quantbase capital anchor economic_fill_timestamp"
                ).replace("Z", "+00:00")
            ).date()
            # The fund allocation fills at an exact time, so it is capital at
            # risk from the start of its recognizing sub-period.
            legs_by_account[("quantbase", account_id)].append(
                _return_leg(
                    amount=amount_value,
                    internal=True,
                    event_day=min(event_day, fill_day),
                    recognition_day=recognition_day,
                    timing=EXACT_TIMESTAMP,
                    record_id=record_id,
                    economic_day=fill_day,
                )
            )
            flow_timing_by_provider["quantbase"].add(_EXACT_TIMESTAMP_FLOW_TIMING)

    for account_strategy in quantbase_allocation_accounts:
        if account_strategy not in quantbase_openings:
            raise ProviderLedgerError(
                "quantbase capital allocation lacks an opening capital anchor"
            )
    for (
        provider_id,
        account_id,
        recognition_day,
    ), strategy_id in quantbase_anchor_strategies.items():
        if not any(
            str(row.get("as_of_date")) == recognition_day
            and row.get("mapping_status") == "MAPPED"
            and row.get("strategy_id") == strategy_id
            for row in by_account.get((provider_id, account_id), [])
        ):
            raise ProviderLedgerError(
                "quantbase capital anchor does not match a mapped recognized NAV"
            )

    members_by_strategy: dict[str, list[_MemberEpoch]] = defaultdict(list)
    for (provider_id, account_id), rows in by_account.items():
        ordered = sorted(rows, key=lambda item: str(item["as_of_date"]))
        values: dict[date, Decimal] = {}
        record_ids: dict[date, str] = {}
        runs: list[list[Mapping[str, Any]]] = []
        run_open = False
        for row in ordered:
            observed_day = _day(row.get("as_of_date"), "NAV date")
            if observed_day in record_ids:
                raise ProviderLedgerError("account NAV observation date is duplicated")
            record_ids[observed_day] = str(row.get("record_id") or "")
            value = _observed_decimal(row.get("nav"), "NAV")
            if value is not None:
                values[observed_day] = value
            strategy = (
                row.get("strategy_id")
                if row.get("mapping_status") == "MAPPED"
                else None
            )
            if not isinstance(strategy, str) or not strategy:
                run_open = False
                continue
            if run_open and runs[-1][0].get("strategy_id") == strategy:
                runs[-1].append(row)
            else:
                runs.append([row])
            run_open = True
        provider_gaps = declared_gaps.get(provider_id, frozenset())
        for run in runs:
            strategy_id = _text(run[0].get("strategy_id"), "strategy_id")
            run_days = [_day(row.get("as_of_date"), "NAV date") for row in run]
            if performance_membership is None:
                segments = [(run_days, _FUNDED_MEMBERSHIP)]
            else:
                intervals = performance_membership.get((account_id, strategy_id), ())
                statuses = {
                    status
                    for start, end, status in intervals
                    if start <= run_days[0] and (end is None or run_days[-1] <= end)
                }
                if len(statuses) == 1:
                    segments = [(run_days, next(iter(statuses)))]
                else:
                    # No single census interval covers the whole contiguous
                    # run: a same-strategy status transition splits it at its
                    # membership boundaries instead of failing the run.
                    segments = _membership_segments(run_days, intervals)
            for segment_days, membership_status in segments:
                if membership_status != _FUNDED_MEMBERSHIP:
                    continue
                first_day, last_day = segment_days[0], segment_days[-1]
                if provider_id == "quantbase":
                    anchor_day = quantbase_openings.get((account_id, strategy_id))
                    if anchor_day is None:
                        if len(segment_days) > 1:
                            raise ProviderLedgerError(
                                "quantbase mapped NAV lacks exactly one opening capital anchor"
                            )
                        continue
                    anchor_value = values.get(anchor_day)
                    if (
                        anchor_day not in segment_days
                        or anchor_value is None
                        or anchor_value <= 0
                    ):
                        raise ProviderLedgerError(
                            "quantbase opening capital anchor does not open its NAV"
                        )
                    # An opening anchor establishes the first funded NAV baseline;
                    # earlier dashboard values are not funded performance.
                    opening: OpeningPoint | None = OpeningPoint(
                        anchor_day,
                        anchor_value,
                        OPENING_FIRST_POSITIVE_ON_OR_AFTER_START,
                    )
                else:
                    opening = opening_point(
                        {
                            day: value
                            for day, value in values.items()
                            if day <= last_day
                        },
                        first_day,
                    )
                if opening is None:
                    continue
                observations = {
                    day: value
                    for day, value in values.items()
                    if opening.as_of <= day <= last_day
                }
                if any(day in provider_gaps for day in observations):
                    raise ProviderLedgerError(
                        "declared NAV gap contains an admitted NAV observation"
                    )
                members_by_strategy[strategy_id].append(
                    _MemberEpoch(
                        provider_id=provider_id,
                        account_id=account_id,
                        strategy_id=strategy_id,
                        opening=opening,
                        last_day=last_day,
                        observations=observations,
                        record_ids={day: record_ids[day] for day in observations},
                        unavailable_days=frozenset(
                            day
                            for day in segment_days
                            if day not in values and day > opening.as_of
                        ),
                        legs=tuple(
                            leg
                            for leg in legs_by_account.get(
                                (provider_id, account_id), ()
                            )
                            if opening.as_of < leg.nav_recognition_date <= last_day
                        ),
                    )
                )

    result: list[dict[str, Any]] = []
    for strategy_id, members in sorted(members_by_strategy.items()):
        links, unavailable = _strategy_path_links(members)
        omitted_days = unavailable.union(
            *(declared_gaps.get(member.provider_id, frozenset()) for member in members)
        )
        for link in links:
            if link.zero_capital_neutral or link.beginning_capital <= 0:
                continue
            if any(link.start_date < day < link.end_date for day in omitted_days):
                # The next observed value spans an explicitly missing source
                # date.  It is valid NAV evidence but not a one-period daily
                # return and therefore cannot enter strategy_returns.
                continue
            components = [
                member
                for member in members
                if member.opening.as_of <= link.start_date
                and link.end_date <= member.last_day
                and (
                    member.observations.get(link.start_date, Decimal(0)) != 0
                    or member.observations.get(link.end_date, Decimal(0)) != 0
                )
            ]
            if not components:
                continue
            day = link.end_date.isoformat()
            providers = sorted({member.provider_id for member in components})
            # A provider that reported no flow has none to time, so it adds no
            # convention; labelling its returns date-only would invent one.
            # The no-flow label applies only when no component has a flow.
            timing_modes = {
                mode
                for provider in providers
                for mode in flow_timing_by_provider.get(provider, ())
            } or {"NO_EXTERNAL_OR_INTERNAL_FLOW"}
            account_ids = sorted({member.account_id for member in components})
            source_record_ids = sorted(
                member.record_ids[link.end_date] for member in components
            )
            result.append(
                {
                    "account_reconciliation_sha256": hashlib.sha256(
                        canonical_json_bytes(
                            {
                                "account_ids": account_ids,
                                "date": day,
                                "source_record_ids": source_record_ids,
                                "strategy_id": strategy_id,
                            }
                        )
                    ).hexdigest(),
                    "component_account_count": len(account_ids),
                    "component_account_ids": account_ids,
                    "beginning_capital": format(link.beginning_capital, "f"),
                    "date": day,
                    "evidence_layer": "ACCOUNT_LIVE",
                    "flow_timing": (
                        next(iter(timing_modes))
                        if len(timing_modes) == 1
                        else "MIXED_PROVIDER_FLOW_TIMING"
                    ),
                    "provider_id": providers[0]
                    if len(providers) == 1
                    else "multi-provider",
                    "return": format(link.period_return, "f"),
                    "return_basis": "NET",
                    "return_type": "TOTAL",
                    "source_record_ids": source_record_ids,
                    "strategy_id": strategy_id,
                }
            )
    return result


def _declared_nav_gap_dates_by_provider(
    manifests: Mapping[str, GenerationManifest],
) -> dict[str, frozenset[date]]:
    """Project explicit provider NAV omissions into return-period boundaries."""

    result: dict[str, frozenset[date]] = {}
    prefix = "nav_missing_date:"
    for provider_id, manifest in manifests.items():
        dates = {
            _day(exclusion.item.removeprefix(prefix), "declared NAV gap date")
            for exclusion in manifest.coverage.declared_exclusions
            if exclusion.item.startswith(prefix)
        }
        if dates:
            result[provider_id] = frozenset(dates)
    return result


def _returns_within_declared_nav_gaps(
    rows: Sequence[Mapping[str, Any]],
    declared_nav_gap_dates_by_provider: Mapping[str, frozenset[date]],
) -> list[Mapping[str, Any]]:
    """Omit retained daily returns whose observation interval crosses a gap."""

    grouped: dict[tuple[str, str, str], list[tuple[int, date]]] = defaultdict(list)
    for index, row in enumerate(rows):
        provider_id = _text(row.get("provider_id"), "strategy return provider_id")
        grouped[
            (
                provider_id,
                _text(row.get("strategy_id"), "strategy return strategy_id"),
                _text(row.get("evidence_layer"), "strategy return evidence_layer"),
            )
        ].append((index, _day(row.get("date"), "strategy return date")))

    omitted: set[int] = set()
    for (provider_id, _strategy_id, _layer), dated_rows in grouped.items():
        gaps = declared_nav_gap_dates_by_provider.get(provider_id, frozenset())
        if not gaps:
            continue
        previous_day: date | None = None
        for index, current_day in sorted(dated_rows, key=lambda item: item[1]):
            if current_day in gaps:
                raise ProviderLedgerError(
                    "declared NAV gap contains a retained strategy return"
                )
            if previous_day is not None and any(
                previous_day < gap < current_day for gap in gaps
            ):
                omitted.add(index)
            previous_day = current_day
    return [row for index, row in enumerate(rows) if index not in omitted]


def _funded_account_live_boundaries(
    financial_contract: Mapping[str, Any],
    *,
    current_source_boundaries: Mapping[str, date] | None = None,
) -> dict[str, tuple[date, date]]:
    """Bound funded returns by the historical snapshot or validated current sources."""

    history = _object(
        financial_contract.get("history_corrections"),
        "financial MVP history_corrections",
    )
    boundaries: dict[str, tuple[date, date]] = {}
    for row in _objects(
        history.get("materialized_segment_identities"),
        "financial MVP materialized_segment_identities",
    ):
        if row.get("evidence_layer") != "ACCOUNT_LIVE":
            continue
        strategy_id = _text(row.get("strategy_id"), "funded strategy_id")
        if strategy_id in boundaries:
            raise ProviderLedgerError("funded ACCOUNT_LIVE interval is duplicated")
        observed_start = _day(row.get("observed_start"), "funded observed_start")
        observed_end = _day(row.get("observed_end"), "funded observed_end")
        if observed_end < observed_start:
            raise ProviderLedgerError("funded ACCOUNT_LIVE interval is reversed")
        boundaries[strategy_id] = (observed_start, observed_end)

    required = {
        _text(row.get("strategy_id"), "required financial MVP strategy_id"): row
        for row in _objects(
            financial_contract.get("strategies"), "financial MVP strategies"
        )
        if row.get("product_requirement") == "REQUIRED"
    }
    if set(boundaries) != set(required):
        raise ProviderLedgerError("funded ACCOUNT_LIVE strategy boundary differs")
    if current_source_boundaries is not None:
        if set(current_source_boundaries) != set(required):
            raise ProviderLedgerError("current funded strategy boundary differs")
        for strategy_id, strategy in required.items():
            membership = _object(strategy.get("funded_membership"), "funded_membership")
            # A historical source-window end is not an economic closure. Keep
            # its conservative first-return date, but cap current returns by
            # source finality and any genuine owner membership end instead.
            start = max(
                boundaries[strategy_id][0],
                _day(membership.get("effective_start"), "funded effective_start"),
            )
            end = current_source_boundaries[strategy_id]
            if type(end) is not date:
                raise ProviderLedgerError("current funded boundary must be a date")
            if membership.get("effective_end") is not None:
                end = min(
                    end, _day(membership["effective_end"], "funded effective_end")
                )
            boundaries[strategy_id] = (start, end)
    return boundaries


def _provider_native_account_return_strategy_ids(
    financial_contract: Mapping[str, Any],
) -> set[str]:
    """Select account-return paths whose materialized authority is a provider."""

    history = _object(
        financial_contract.get("history_corrections"),
        "financial MVP history_corrections",
    )
    native_source_ids = frozenset(_PROVIDER_SOURCE_SEGMENTS.values())
    return {
        _text(row.get("strategy_id"), "provider-native strategy_id")
        for row in _objects(
            history.get("materialized_segment_identities"),
            "financial MVP materialized_segment_identities",
        )
        if row.get("evidence_layer") == "ACCOUNT_LIVE"
        and row.get("source_id") in native_source_ids
    }


def _validate_provider_native_strategy_evidence(
    evidence_rows: Sequence[Mapping[str, Any]],
    strategy_ids: set[str] | frozenset[str],
    manifests: Mapping[str, GenerationManifest],
) -> None:
    """Require provider-native evidence to name exact current manifest artifacts."""

    evidence_by_strategy = {
        _text(row.get("strategy_id"), "strategy evidence strategy_id"): row
        for row in evidence_rows
    }
    for strategy_id in sorted(strategy_ids):
        row = evidence_by_strategy.get(strategy_id)
        if row is None:
            raise ProviderLedgerError(
                f"provider-native strategy evidence is absent: {strategy_id}"
            )
        provider_id = _text(
            row.get("provider_id"), "provider-native evidence provider_id"
        )
        manifest = manifests.get(provider_id)
        if manifest is None or row.get("generation_id") != manifest.generation_id:
            raise ProviderLedgerError(
                "provider-native strategy evidence generation differs"
            )
        artifacts = {artifact.artifact_id: artifact for artifact in manifest.artifacts}
        sources = _object(row.get("sources"), "provider-native evidence sources")
        bound_artifact_count = 0
        for source in sources.values():
            source_row = _object(source, "provider-native evidence source")
            artifact_id = source_row.get("artifact_id")
            if artifact_id is None:
                continue
            artifact = artifacts.get(
                _text(artifact_id, "provider-native evidence artifact_id")
            )
            if artifact is None:
                raise ProviderLedgerError(
                    "provider-native evidence artifact is absent from current manifest"
                )
            if (
                source_row.get("sha256") != artifact.sha256
                or source_row.get("size_bytes") != artifact.size_bytes
            ):
                raise ProviderLedgerError(
                    "provider-native evidence provider artifact identity differs"
                )
            bound_artifact_count += 1
        if bound_artifact_count == 0:
            raise ProviderLedgerError(
                "provider-native strategy evidence lacks a current manifest artifact"
            )


def _account_live_returns_within_funded_boundaries(
    rows: Sequence[Mapping[str, Any]],
    boundaries: Mapping[str, tuple[date, date]],
) -> list[Mapping[str, Any]]:
    """Keep required strategy returns only inside accepted funded intervals."""

    result: list[Mapping[str, Any]] = []
    for row in rows:
        strategy_id = _text(row.get("strategy_id"), "strategy return strategy_id")
        boundary = boundaries.get(strategy_id)
        if row.get("evidence_layer") != "ACCOUNT_LIVE" or boundary is None:
            result.append(row)
            continue
        observed = _day(row.get("date"), "strategy return date")
        if boundary[0] <= observed <= boundary[1]:
            result.append(row)
    return result


_ROLLFORWARD_FIELDS: Final = (
    "account_reconciliation_sha256",
    "beginning_capital",
    "component_account_count",
    "component_account_ids",
    "flow_timing",
    "source_record_ids",
)
_ROLLFORWARD_SHA256: Final = re.compile(r"^[0-9a-f]{64}$")


def _complete_broker_rollforward(row: Mapping[str, Any]) -> bool:
    """Require a usable complete broker rollforward before enriching a return."""

    digest = row.get("account_reconciliation_sha256")
    if not isinstance(digest, str) or _ROLLFORWARD_SHA256.fullmatch(digest) is None:
        return False
    try:
        beginning_capital = _decimal(
            row.get("beginning_capital"), "broker beginning capital"
        )
    except ProviderLedgerError:
        return False
    if beginning_capital <= 0:
        return False
    account_ids = row.get("component_account_ids")
    source_record_ids = row.get("source_record_ids")
    component_count = row.get("component_account_count")
    flow_timing = row.get("flow_timing")
    return (
        isinstance(account_ids, list)
        and bool(account_ids)
        and all(isinstance(value, str) and value.strip() for value in account_ids)
        and len(set(account_ids)) == len(account_ids)
        and isinstance(component_count, int)
        and not isinstance(component_count, bool)
        and component_count > 0
        and component_count == len(account_ids)
        and isinstance(flow_timing, str)
        and bool(flow_timing.strip())
        and isinstance(source_record_ids, list)
        and bool(source_record_ids)
        and all(isinstance(value, str) and value.strip() for value in source_record_ids)
    )


def _merge_account_returns(
    source_rows: Sequence[Mapping[str, Any]],
    broker_rows: Sequence[Mapping[str, Any]],
    strategy_names: Mapping[str, str],
    *,
    provider_native_strategy_ids: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Select the admitted-NAV recompute as every ACCOUNT_LIVE authority.

    A retained tracker or pinned-segment return is stale evidence wherever the
    admitted NAV recomputes the strategy: it never overrides the recompute.
    Retained ACCOUNT_LIVE rows survive only for strategies the admitted NAV
    does not cover; the superseded rows stay comparison evidence in
    ``_strategy_return_overlap_checks``.
    """

    for broker_row in broker_rows:
        if not _complete_broker_rollforward(broker_row):
            raise ProviderLedgerError(
                "recomputed account return lacks a complete NAV rollforward"
            )
    recomputed = {
        str(row["strategy_id"])
        for row in broker_rows
        if row.get("evidence_layer") == "ACCOUNT_LIVE"
    }
    superseded = set(provider_native_strategy_ids) | recomputed
    result = [
        dict(item)
        for item in source_rows
        if not (
            item.get("evidence_layer") == "ACCOUNT_LIVE"
            and str(item.get("strategy_id")) in superseded
        )
    ]
    recomputed_rows: list[dict[str, Any]] = []
    for broker_row in broker_rows:
        strategy_id = str(broker_row["strategy_id"])
        if strategy_id not in strategy_names:
            raise ProviderLedgerError(
                "recomputed account return lacks a provenance strategy name: "
                f"{strategy_id}"
            )
        recomputed_rows.append(
            {
                **broker_row,
                "cost": None,
                "strategy_name": strategy_names[strategy_id],
            }
        )
    result.extend(recomputed_rows)
    result.sort(
        key=lambda item: (
            str(item["strategy_id"]),
            str(item["date"]),
            str(item["evidence_layer"]),
        )
    )
    return result


def _strategy_return_overlap_checks(
    source_rows: Sequence[Mapping[str, Any]],
    broker_rows: Sequence[Mapping[str, Any]],
    *,
    provider_native_strategy_ids: set[str] | frozenset[str] = frozenset(),
) -> list[dict[str, object]]:
    """Publish how every superseded retained path differs from the recompute.

    A recomputed strategy whose retained rows are fully date-disjoint from the
    recompute still publishes its overlap row: the retained-only dates are the
    comparison evidence that the recompute supersedes a disjoint retained path.
    """

    tolerance = Decimal("0.000001")
    source = {
        (str(row["strategy_id"]), str(row["date"])): row
        for row in source_rows
        if row.get("evidence_layer") == "ACCOUNT_LIVE"
    }
    recomputed_dates: dict[str, set[str]] = defaultdict(set)
    comparisons: dict[str, list[tuple[str, Decimal, Decimal, Decimal]]] = defaultdict(
        list
    )
    for broker in broker_rows:
        identity = (str(broker["strategy_id"]), str(broker["date"]))
        recomputed_dates[identity[0]].add(identity[1])
        inherited = source.get(identity)
        if inherited is None:
            continue
        comparisons[identity[0]].append(
            (
                identity[1],
                _decimal(inherited["return"], "inherited strategy return"),
                _decimal(broker["return"], "broker strategy return"),
                _decimal(
                    broker.get("beginning_capital") or "0", "broker beginning capital"
                ),
            )
        )
    retained_strategies = {
        str(row["strategy_id"])
        for row in source_rows
        if row.get("evidence_layer") == "ACCOUNT_LIVE"
    }
    disjoint_recomputed = {
        strategy_id
        for strategy_id in recomputed_dates
        if strategy_id in retained_strategies and strategy_id not in comparisons
    }
    rows: list[dict[str, object]] = []
    for strategy_id in sorted([*comparisons, *disjoint_recomputed]):
        comparisons_for_strategy = comparisons.get(strategy_id, [])
        differences = [abs(item[1] - item[2]) for item in comparisons_for_strategy]
        divergences = [
            {
                "absolute_difference": format(abs(retained - recomputed), "f"),
                "date": day,
                "estimated_dollar_impact": format(
                    abs(retained - recomputed) * capital, "f"
                ),
                "recomputed_return": format(recomputed, "f"),
                "retained_return": format(retained, "f"),
            }
            for day, retained, recomputed, capital in sorted(comparisons_for_strategy)
            if abs(retained - recomputed) > tolerance
        ]
        retained_only = sorted(
            day
            for source_strategy, day in source
            if source_strategy == strategy_id
            and day not in recomputed_dates[strategy_id]
        )
        dollar_impacts = [
            _decimal(item["estimated_dollar_impact"], "divergence impact")
            for item in divergences
        ]
        rows.append(
            {
                "adjudication": (
                    "CONTRACT_SELECTED_PROVIDER_GENERATION; retained tracker path "
                    "is comparison evidence only"
                    if strategy_id in provider_native_strategy_ids
                    else "ADMITTED_NAV_RECOMPUTE; retained tracker path is "
                    "comparison evidence only"
                ),
                "authority_effect": (
                    "CURRENT_PROVIDER_ACCOUNT_PATH_PROMOTED; "
                    "RETAINED_ACCOUNT_PATH_SUPERSEDED"
                ),
                "blocking": False,
                "check_id": f"strategy-return-overlap-{strategy_id}",
                "compared_date_count": len(differences),
                "divergences": divergences,
                "exception_date_count": len(divergences),
                "maximum_absolute_difference": (
                    format(max(differences), "f") if differences else "0"
                ),
                "maximum_estimated_dollar_impact": (
                    format(max(dollar_impacts), "f") if dollar_impacts else "0"
                ),
                "retained_only_dates": retained_only,
                "status": ("PASS_WITH_ADJUDICATED_VARIANCE" if divergences else "PASS"),
                "strategy_id": strategy_id,
                "tolerance": format(tolerance, "f"),
            }
        )
    return rows


def _path_statistics(rows: Sequence[Mapping[str, Any]]) -> dict[str, object]:
    ordered = sorted(rows, key=lambda item: str(item["date"]))
    if not ordered:
        raise ProviderLedgerError("strategy path is empty")
    wealth = Decimal(1)
    high = Decimal(1)
    maximum_drawdown = Decimal(0)
    for row in ordered:
        wealth *= Decimal(1) + _decimal(row["return"], "strategy return")
        high = max(high, wealth)
        maximum_drawdown = min(maximum_drawdown, wealth / high - Decimal(1))
    return {
        "cumulative_return": format(wealth - Decimal(1), "f"),
        "current_drawdown": format(wealth / high - Decimal(1), "f"),
        "maximum_drawdown": format(maximum_drawdown, "f"),
        "observed_end": str(ordered[-1]["date"]),
        "observed_start": str(ordered[0]["date"]),
        "return_observations": len(ordered),
    }


def _refresh_strategy_evidence(
    rows: Sequence[Mapping[str, Any]],
    evidence_rows: Sequence[Mapping[str, Any]],
    strategy_names: Mapping[str, str],
    provider_generations: Mapping[str, ProviderGenerationIdentity],
    provider_as_of_dates: Mapping[str, date],
) -> list[dict[str, Any]]:
    existing = {str(item["strategy_id"]): dict(item) for item in evidence_rows}
    by_strategy_layer: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(
        list
    )
    for row in rows:
        layer = str(row.get("evidence_layer"))
        if layer in {"ACCOUNT_LIVE", "PROVIDER_LIVE", "MODEL_LIVE", "COPY_RECORD"}:
            by_strategy_layer[(str(row["strategy_id"]), layer)].append(row)
    refreshed: list[dict[str, Any]] = []
    strategy_ids = sorted({strategy_id for strategy_id, _ in by_strategy_layer})
    for strategy_id in strategy_ids:
        prior = existing.get(strategy_id, {})
        account_rows = by_strategy_layer.get((strategy_id, "ACCOUNT_LIVE"), [])
        provider_rows = by_strategy_layer.get((strategy_id, "PROVIDER_LIVE"), [])
        model_rows = by_strategy_layer.get((strategy_id, "MODEL_LIVE"), [])
        copy_rows = by_strategy_layer.get((strategy_id, "COPY_RECORD"), [])
        account_providers = sorted(
            {
                str(item["provider_id"])
                for item in account_rows
                if item.get("provider_id")
            }
        )
        provider_providers = sorted(
            {
                str(item["provider_id"])
                for item in provider_rows
                if item.get("provider_id")
            }
        )
        account_provider_id = (
            account_providers[0]
            if len(account_providers) == 1
            else str(prior.get("provider_id", "portfolio-tracker"))
        )
        prior_provider = (
            dict(prior["provider"])
            if isinstance(prior.get("provider"), Mapping)
            else {}
        )
        provider_provider_id = str(
            prior_provider.get("provider_id")
            or (
                prior.get("provider_id")
                if prior_provider
                else provider_providers[0]
                if len(provider_providers) == 1
                else "portfolio-tracker"
            )
        )
        accepted_provider_rows = [
            item
            for item in provider_rows
            if str(item.get("provider_id")) == provider_provider_id
        ] or provider_rows
        if not provider_rows and (model_rows or copy_rows) and not prior_provider:
            provider_provider_id = str(
                (model_rows or copy_rows)[0].get("provider_id") or provider_provider_id
            )
        top_provider_id = account_provider_id if account_rows else provider_provider_id
        top_generation = provider_generations.get(top_provider_id)
        refreshed_row = {
            **prior,
            "evidence_layer": ("ACCOUNT_LIVE" if account_rows else "PROVIDER_LIVE"),
            "generation_as_of_date": (
                provider_as_of_dates[top_provider_id].isoformat()
                if top_generation is not None
                else prior.get("generation_as_of_date")
            ),
            "generation_id": (
                top_generation.generation_id
                if top_generation is not None
                else prior.get("generation_id")
            ),
            "provider_id": top_provider_id,
            "sources": prior.get("sources")
            or {
                (
                    "account_returns" if account_rows else "provider_returns"
                ): "portfolio/strategy-returns.csv"
            },
            "strategy_id": strategy_id,
            "strategy_name": strategy_names[strategy_id],
        }
        if account_rows:
            account_generation = provider_generations.get(account_provider_id)
            account_scopes = []
            account_ids = sorted(
                {
                    str(account_id)
                    for row in account_rows
                    for account_id in row.get("component_account_ids", [])
                }
            )
            if not account_ids:
                raise ProviderLedgerError(
                    f"ACCOUNT_LIVE strategy evidence lacks account scope: {strategy_id}"
                )
            for account_id in account_ids:
                scoped_rows = [
                    row
                    for row in account_rows
                    if account_id in row.get("component_account_ids", [])
                ]
                account_scopes.append(
                    {
                        "account_id": account_id,
                        "observed_end": max(str(row["date"]) for row in scoped_rows),
                        "observed_start": min(str(row["date"]) for row in scoped_rows),
                        "reconciliation_sha256": hashlib.sha256(
                            canonical_json_bytes(
                                {
                                    "account_id": account_id,
                                    "rows": [
                                        {
                                            "date": str(row["date"]),
                                            "provider_id": str(row["provider_id"]),
                                            "return": str(row["return"]),
                                            "source_record_ids": sorted(
                                                str(value)
                                                for value in row.get(
                                                    "source_record_ids", []
                                                )
                                            ),
                                        }
                                        for row in sorted(
                                            scoped_rows,
                                            key=lambda item: str(item["date"]),
                                        )
                                    ],
                                    "strategy_id": strategy_id,
                                }
                            )
                        ).hexdigest(),
                    }
                )
            refreshed_row["account"] = {
                **_path_statistics(account_rows),
                "account_scopes": account_scopes,
                "generation_as_of_date": (
                    provider_as_of_dates[account_provider_id].isoformat()
                    if account_generation is not None
                    else prior.get("generation_as_of_date")
                ),
                "generation_id": (
                    account_generation.generation_id
                    if account_generation is not None
                    else prior.get("generation_id")
                ),
                "provider_id": account_provider_id,
            }
        else:
            # A prior receipt may describe account-live evidence that is no
            # longer admitted by the current source facts. Do not retain that
            # stale account scope on a provider-only refreshed receipt.
            refreshed_row.pop("account", None)
        if model_rows or copy_rows:
            # The old single provider block meant the copy. `provider` now holds the
            # model's own live record (layer MODEL_LIVE) and `copy_record` the owner's
            # P123 copy; each is recomputed from this generation, never carried.
            refreshed_row.pop("provider", None)
            if model_rows:
                refreshed_row.pop("provider_live", None)
            prior_copy = prior_provider
            prior_provider = {}
            accepted_provider_rows = []
            copy_entity_id = str(copy_rows[0]["entity_id"]) if copy_rows else None
            for key, layer_rows in (
                ("provider", model_rows),
                ("copy_record", copy_rows),
            ):
                refreshed_row.pop(key, None)
                if not layer_rows:
                    continue
                entities = sorted({str(item["entity_id"]) for item in layer_rows})
                block_provider = str(layer_rows[0]["provider_id"])
                if len(entities) != 1:
                    raise ProviderLedgerError(
                        f"{key} block mixes entities in {strategy_id}"
                    )
                refreshed_row[key] = {
                    **_path_statistics(layer_rows),
                    **(
                        {
                            k: prior_copy[k]
                            for k in ("cash_added_semantics", "model_entity_id")
                            if k in prior_copy
                        }
                        if key == "copy_record"
                        else {}
                    ),
                    "entity_id": entities[0],
                    **(
                        {
                            "copy_entity_id": copy_entity_id,
                            "model_entity_id": entities[0],
                        }
                        if key == "provider" and copy_entity_id
                        else {}
                    ),
                    "evidence_layer": "MODEL_LIVE"
                    if key == "provider"
                    else "COPY_RECORD",
                    "generation_as_of_date": (
                        provider_as_of_dates[block_provider].isoformat()
                        if provider_generations.get(block_provider) is not None
                        else None
                    ),
                    "generation_id": str(layer_rows[0]["generation_id"]),
                    "provider_id": block_provider,
                    "return_series_sha256": hashlib.sha256(
                        canonical_json_bytes(
                            [
                                {"date": str(i["date"]), "return": str(i["return"])}
                                for i in sorted(
                                    layer_rows, key=lambda i: str(i["date"])
                                )
                            ]
                        )
                    ).hexdigest(),
                }
            if "provider" in refreshed_row and "copy_record" in refreshed_row:
                if (
                    refreshed_row["provider"]["entity_id"]
                    == refreshed_row["copy_record"]["entity_id"]
                ):
                    raise ProviderLedgerError(
                        f"model live and copy record are one entity in {strategy_id}"
                    )
        if accepted_provider_rows or prior_provider:
            provider_generation = provider_generations.get(provider_provider_id)
            if accepted_provider_rows:
                # An admitted path supersedes a prior declaration that none existed.
                refreshed_row.pop("provider_live", None)
            refreshed_row["provider"] = {
                **prior_provider,
                **(
                    _path_statistics(accepted_provider_rows)
                    if accepted_provider_rows
                    else {}
                ),
                "generation_as_of_date": (
                    provider_as_of_dates[provider_provider_id].isoformat()
                    if provider_generation is not None and accepted_provider_rows
                    else prior_provider.get("generation_as_of_date")
                    or prior.get("generation_as_of_date")
                ),
                "generation_id": (
                    provider_generation.generation_id
                    if provider_generation is not None and accepted_provider_rows
                    else prior_provider.get("generation_id")
                    or prior.get("generation_id")
                ),
                "provider_id": provider_provider_id,
            }
        refreshed.append(refreshed_row)
    _require_distinct_provider_live_blocks(refreshed)
    return refreshed


def _require_distinct_provider_live_blocks(
    rows: Sequence[Mapping[str, Any]],
) -> None:
    """Refuse strategy evidence whose provider-live block is another strategy's copy.

    A prior receipt's provider block is carried forward whenever no provider returns
    are admitted for the strategy, so a block pasted into the wrong row would otherwise
    survive every rebuild and be presented as that strategy's own provider-live book.
    A strategy whose provider-live path is not admitted declares so with a
    `provider_live` object instead of carrying a path.
    """

    for row in rows:
        declared = row.get("provider_live")
        if declared is None:
            continue
        if (
            not isinstance(declared, Mapping)
            or declared.get("status") != "UNAVAILABLE"
            or not isinstance(declared.get("reason_code"), str)
            or not declared["reason_code"]
        ):
            raise ProviderLedgerError(
                "strategy evidence provider_live must declare status UNAVAILABLE "
                f"with a reason_code: {row.get('strategy_id')}"
            )
        if row.get("provider") is not None:
            raise ProviderLedgerError(
                "strategy evidence carries a provider-live path and declares it "
                f"unavailable: {row.get('strategy_id')}"
            )
    shared = shared_provider_live_blocks(rows)
    if shared:
        raise ProviderLedgerError(
            "strategy evidence provider-live block is shared by strategies: "
            + ", ".join(f"{first}={second}" for first, second in shared)
        )


def _p123_declaration(item: Mapping[str, Any]) -> dict[str, Any] | None:
    """Normalise a strategy evidence row to (provider id, copy id, model id).

    A first declaration names the owner's copy as the provider entity and the model
    book as `model_entity_id`. A refreshed row holds the model's record in `provider`
    (layer MODEL_LIVE) and the copy in `copy_record`; either may be the only block.
    """

    provider = item.get("provider")
    copy = item.get("copy_record")
    provider = provider if isinstance(provider, dict) else {}
    copy = copy if isinstance(copy, dict) else {}
    if not provider and not copy:
        return None
    if provider.get("evidence_layer") == "MODEL_LIVE":
        copy_id = provider.get("copy_entity_id") or copy.get("entity_id")
        model_id = provider.get("entity_id")
    elif provider:
        copy_id = provider.get("entity_id")
        model_id = provider.get("model_entity_id")
    else:
        copy_id = copy.get("entity_id")
        model_id = copy.get("model_entity_id")
    provider_id = provider.get("provider_id") or copy.get("provider_id")
    return {
        "provider_id": provider_id or item.get("provider_id"),
        "entity_id": copy_id,
        "model_entity_id": model_id,
    }


def _portfolio123_provider_returns(
    provider_ref: Mapping[str, Any],
    manifest: GenerationManifest,
    evidence_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    p123_rows = [
        {**item, "provider": declared}
        for item in evidence_rows
        if (declared := _p123_declaration(item)) is not None
        and (
            declared.get("provider_id") == "portfolio123"
            or item.get("provider_id") == "portfolio123"
        )
        and item.get("generation_id") == manifest.generation_id
        and declared.get("entity_id") not in {None, ""}
    ]
    if not p123_rows:
        return []
    root = Path(_text(provider_ref["root"], "portfolio123.root")).resolve()
    generation_root = root / "generations" / manifest.generation_id
    equity_path = _exact_file(
        generation_root,
        Path("tables/har_equity_curve.parquet"),
        "Portfolio123 equity curve",
    )
    performance_path = _exact_file(
        generation_root,
        Path("tables/har_managed_performance.parquet"),
        "Portfolio123 managed performance",
    )
    equity_artifact = next(
        (
            item
            for item in manifest.artifacts
            if item.artifact_id == "tables/har_equity_curve.parquet"
        ),
        None,
    )
    performance_artifact = next(
        (
            item
            for item in manifest.artifacts
            if item.artifact_id == "tables/har_managed_performance.parquet"
        ),
        None,
    )
    if equity_artifact is None or hash_file(equity_path) != (
        equity_artifact.sha256,
        equity_artifact.size_bytes,
    ):
        raise ProviderLedgerError("Portfolio123 equity curve differs from its manifest")
    if performance_artifact is None or hash_file(performance_path) != (
        performance_artifact.sha256,
        performance_artifact.size_bytes,
    ):
        raise ProviderLedgerError(
            "Portfolio123 managed performance differs from its manifest"
        )
    try:
        import pyarrow.parquet as pq  # type: ignore[import-untyped]

        equity_table = pq.read_table(
            equity_path,
            columns=["_entity_id", "Date", "Total Equity", "Cash Added"],
        )
    except Exception as exc:
        raise ProviderLedgerError("Portfolio123 equity curve is unreadable") from exc
    try:
        performance_table = pq.read_table(
            performance_path,
            columns=["_entity_id", "field", "value"],
        )
    except Exception as exc:
        raise ProviderLedgerError(
            "Portfolio123 managed performance is unreadable"
        ) from exc
    selected: dict[str, dict[str, str]] = {
        _text(item["provider"].get("entity_id"), "Portfolio123 entity_id"): {}
        for item in p123_rows
    }
    model_entity_ids = {
        str(item["provider"]["model_entity_id"])
        for item in p123_rows
        if item["provider"].get("model_entity_id") not in {None, ""}
    }
    equity_observations: dict[str, dict[date, tuple[Decimal, Decimal]]] = {
        entity_id: {} for entity_id in selected | dict.fromkeys(model_entity_ids)
    }
    for row in equity_table.to_pylist():
        entity_id = str(row.get("_entity_id") or "")
        if entity_id not in equity_observations:
            continue
        observed = _day(str(row.get("Date") or ""), "Portfolio123 equity date")
        equity_value = _decimal(row.get("Total Equity"), "Portfolio123 equity")
        cash_added = _decimal(row.get("Cash Added") or "0", "Portfolio123 cash added")
        if equity_value <= 0:
            raise ProviderLedgerError("Portfolio123 equity must be positive")
        equity_observation = (equity_value, cash_added)
        prior_observation = equity_observations[entity_id].get(observed)
        if prior_observation is not None and prior_observation != equity_observation:
            raise ProviderLedgerError(
                "Portfolio123 equity curve has conflicting duplicate dates"
            )
        equity_observations[entity_id][observed] = equity_observation

    for row in performance_table.to_pylist():
        entity_id = str(row.get("_entity_id") or "")
        if entity_id not in selected:
            continue
        field = _text(row.get("field"), "Portfolio123 managed performance field")
        selected_value = _text(
            row.get("value"), "Portfolio123 managed performance value"
        )
        prior_selected_value = selected[entity_id].get(field)
        if prior_selected_value is not None and prior_selected_value != selected_value:
            raise ProviderLedgerError(
                "Portfolio123 managed performance has conflicting captures"
            )
        selected[entity_id][field] = selected_value

    result: list[dict[str, Any]] = []
    required_fields = {"data", "date", "dateLast", "panels"}
    for p123 in p123_rows:
        entity_id = _text(p123["provider"].get("entity_id"), "Portfolio123 entity_id")
        fields = selected[entity_id]
        if not required_fields <= set(fields):
            raise ProviderLedgerError(
                f"Portfolio123 provider path is unavailable: {entity_id}"
            )
        try:
            performance_start = _day(fields["date"], "Portfolio123 managed start")
            performance_end = _day(fields["dateLast"], "Portfolio123 managed end")
            data = json.loads(fields["data"], parse_float=Decimal, parse_int=Decimal)
            panels = json.loads(fields["panels"])
        except (ValueError, json.JSONDecodeError) as exc:
            raise ProviderLedgerError(
                "Portfolio123 managed performance is invalid"
            ) from exc
        if not isinstance(data, list) or not isinstance(panels, list):
            raise ProviderLedgerError("Portfolio123 managed performance shape differs")
        graphs = [
            graph
            for panel in panels
            if isinstance(panel, dict)
            for graph in panel.get("graphs", [])
            if isinstance(graph, dict)
        ]
        if not any(
            graph.get("idx") == 0 and graph.get("s") == "Strategy" for graph in graphs
        ) or not any(
            graph.get("idx") == 1 and graph.get("s") == "Total Value"
            for graph in graphs
        ):
            raise ProviderLedgerError(
                "Portfolio123 managed performance selector differs"
            )
        calendar: list[date] = []
        observed = performance_start
        while observed <= performance_end:
            if observed.weekday() < 5:
                calendar.append(observed)
            observed += timedelta(days=1)
        if len(calendar) != len(data):
            raise ProviderLedgerError(
                "Portfolio123 managed performance calendar differs"
            )
        # Each observation is [marker, Strategy, Total Value]: `panels` names
        # the two graphs, Strategy at idx 0 and Total Value at idx 1, and the
        # leading element is a marker outside that indexing. The reconciliation
        # curve carries the same pair in its own two columns, so the existing
        # element-wise check against it holds; only the performance level was
        # read from the wrong element. Taking the marker as the level collapsed
        # every return onto the three values the marker takes.
        parsed: list[tuple[date, Decimal, Decimal, Decimal]] = []
        for observed, raw in zip(calendar, data, strict=True):
            if not isinstance(raw, list) or len(raw) != 3:
                raise ProviderLedgerError(
                    "Portfolio123 managed performance observation differs"
                )
            level = _decimal(raw[1], "Portfolio123 managed strategy level")
            total_value = _decimal(raw[2], "Portfolio123 managed total value")
            if level <= 0 or total_value < 0:
                raise ProviderLedgerError(
                    "Portfolio123 managed performance contains invalid values"
                )
            parsed.append((observed, level, level, total_value))
        if len(parsed) < 2:
            raise ProviderLedgerError(
                f"Portfolio123 provider path is unavailable: {entity_id}"
            )
        ordered_equity = sorted(equity_observations[entity_id].items())
        overlap = 0
        for observed, _level, curve_level, curve_total in parsed:
            if observed not in equity_observations[entity_id]:
                continue
            overlap += 1
            if equity_observations[entity_id][observed] != (curve_level, curve_total):
                raise ProviderLedgerError(
                    "Portfolio123 managed performance and equity differ"
                )
        if len(ordered_equity) < 2 or overlap < 2:
            raise ProviderLedgerError(
                "Portfolio123 managed performance/equity overlap is insufficient"
            )
        for managed_previous, managed_current in zip(parsed, parsed[1:], strict=False):
            period_return = managed_current[1] / managed_previous[1] - Decimal(1)
            if period_return <= -1:
                raise ProviderLedgerError("Portfolio123 provider return is invalid")
            result.append(
                {
                    "cost": None,
                    "date": managed_current[0].isoformat(),
                    "entity_id": entity_id,
                    # The managed series is P123's bookkeeping of the owner following
                    # a model (the copy). It is account-side evidence, never the
                    # model's or the provider's live record (RULING-E D2).
                    "evidence_layer": "COPY_RECORD",
                    "generation_id": manifest.generation_id,
                    "provider_id": "portfolio123",
                    "return": format(period_return, "f"),
                    "return_basis": "OBSERVED",
                    "return_type": "TOTAL",
                    "strategy_id": str(p123["strategy_id"]),
                    "strategy_name": str(p123["strategy_name"]),
                }
            )
    for p123 in p123_rows:
        model_id = p123["provider"].get("model_entity_id")
        if model_id in {None, ""}:
            continue
        ordered_model = sorted(equity_observations[str(model_id)].items())
        if len(ordered_model) < 2:
            raise ProviderLedgerError(
                f"Portfolio123 model live curve is unavailable: {model_id}"
            )
        previous_equity = ordered_model[0][1][0]
        for observed, (equity_value, cash_added) in ordered_model[1:]:
            period_return = (equity_value - cash_added) / previous_equity - Decimal(1)
            if period_return <= -1:
                raise ProviderLedgerError("Portfolio123 model return is invalid")
            previous_equity = equity_value
            result.append(
                {
                    "cost": None,
                    "date": observed.isoformat(),
                    "entity_id": str(model_id),
                    "evidence_layer": "MODEL_LIVE",
                    "generation_id": manifest.generation_id,
                    "provider_id": str(
                        p123["provider"].get("provider_id") or p123.get("provider_id")
                    ),
                    "return": format(period_return, "f"),
                    "return_basis": "OBSERVED",
                    "return_type": "TOTAL",
                    "strategy_id": str(p123["strategy_id"]),
                    "strategy_name": str(p123["strategy_name"]),
                }
            )
    result.sort(
        key=lambda item: (
            str(item["strategy_id"]),
            str(item["evidence_layer"]),
            str(item["date"]),
        )
    )
    return result


def _quantbase_csv_cell(value: object) -> str:
    """Match the retained HAR-to-CSV converter's scalar projection."""

    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, float):
        return repr(value)
    return str(value)


def _quantbase_har_activity_entries(har: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Every successful bare GET of the account-activity route in one HAR."""

    log = har.get("log")
    if not isinstance(log, Mapping):
        raise ProviderLedgerError("Quantbase account activity HAR shape differs")
    entries = log.get("entries")
    if not isinstance(entries, list):
        raise ProviderLedgerError("Quantbase account activity HAR shape differs")
    matches: list[Mapping[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        request = entry.get("request")
        response = entry.get("response")
        if not isinstance(request, Mapping) or not isinstance(response, Mapping):
            continue
        raw_url = request.get("url")
        if not isinstance(raw_url, str):
            continue
        parsed_url = urlsplit(raw_url)
        if (
            request.get("method") == "GET"
            and parsed_url.scheme == "https"
            and parsed_url.hostname == "qbapi3.com"
            and re.fullmatch(r"/api/users/[^/]+/accounts/activity/", parsed_url.path)
            and parsed_url.query == ""
            and request.get("queryString") == []
            and response.get("status") == 200
        ):
            matches.append(entry)
    return matches


def _quantbase_capture_time(match: Mapping[str, Any]) -> datetime:
    """The HAR entry's ``startedDateTime`` as a parsed timestamp."""

    try:
        capture_observed_at = datetime.fromisoformat(
            _text(
                match.get("startedDateTime"),
                "Quantbase account activity startedDateTime",
            ).replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise ProviderLedgerError(
            "Quantbase account activity capture time is invalid"
        ) from exc
    return capture_observed_at


def _quantbase_har_response(match: Mapping[str, Any]) -> Any:
    """The decoded JSON body of a matched HAR entry."""

    response = match["response"]
    content = response.get("content")
    if not isinstance(content, Mapping) or not isinstance(content.get("text"), str):
        raise ProviderLedgerError("Quantbase account activity HAR response is missing")
    response_text = content["text"]
    if content.get("encoding") == "base64":
        try:
            response_text = base64.b64decode(response_text, validate=True).decode(
                "utf-8"
            )
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProviderLedgerError(
                "Quantbase account activity HAR response encoding differs"
            ) from exc
    elif content.get("encoding") not in {None, ""}:
        raise ProviderLedgerError(
            "Quantbase account activity HAR response encoding differs"
        )
    try:
        har_response = json.loads(response_text)
    except json.JSONDecodeError as exc:
        raise ProviderLedgerError(
            "Quantbase account activity HAR response is not JSON"
        ) from exc
    return har_response


def _quantbase_retired_capture(value: object) -> dict[str, Any]:
    """The published ledger that proved a raw recording which no longer exists.

    A raw recording holds login data and can be gone when its cycle is rebuilt.  The
    declaration names the published generation and the coverage claim it admitted;
    ``build_catalog`` then accepts the rebuild only if it IS that generation, whose
    admissions hash the claim.  Nothing new can be admitted this way.
    """

    name = "quantbase_retired_capture"
    ref = _object(value, name)
    if set(ref) != {"flow_coverage", "generation_id", "generation_root"}:
        raise ProviderLedgerError(f"{name} keys differ")
    claim = _object(ref["flow_coverage"], f"{name}.flow_coverage")
    if set(claim) != {
        "capture_observed_at",
        "effective_end",
        "effective_start",
        "record_count",
        "source_artifact_ids",
    }:
        raise ProviderLedgerError(f"{name}.flow_coverage keys differ")
    root = Path(_text(ref["generation_root"], f"{name}.generation_root"))
    path = _exact_file(root, Path("generation.json"), name)
    published, _digest, _size = _manifest(path, hash_file(path)[0], name)
    if published.generation_id != ref["generation_id"]:
        raise ProviderLedgerError(f"{name} names another generation")
    return {
        "claim": claim,
        "generation_id": published.generation_id,
        "quantbase_manifest_sha256": _find_manifest_artifact(
            published, "providers/quantbase/generation.json", name
        ).sha256,
    }


def _quantbase_flow_coverage(
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    known_accounts: set[str],
    retired: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Prove the account-activity CSV is the complete captured API response."""

    csv_artifact_id = "source/csv/account_activity.csv"
    legacy_capture_ids = (
        "source/har/quantbase_20260902_171237.har",
        "source/har_output/responses/0274_qbapi3.com_200_application_json.json",
    )
    current_capture_ids = (
        "source/capture/account-activity-request-proof.json",
        "source/capture/account-activity-response.json",
    )
    declared_artifact_ids = {artifact.artifact_id for artifact in manifest.artifacts}
    declared_legacy_ids = declared_artifact_ids & set(legacy_capture_ids)
    declared_current_ids = declared_artifact_ids & set(current_capture_ids)
    # A native HAR declared by role (schema version 1, not the legacy-unknown pair).
    role_har_ids = tuple(
        sorted(
            artifact.artifact_id
            for artifact in manifest.artifacts
            if artifact.schema_name == "quantbase-native-har"
            and artifact.schema_version == "1"
        )
    )
    if not declared_legacy_ids and not declared_current_ids and not role_har_ids:
        return {}
    if (
        declared_legacy_ids not in (set(), set(legacy_capture_ids))
        or declared_current_ids not in (set(), set(current_capture_ids))
        or (declared_legacy_ids and declared_current_ids)
        or (role_har_ids and (declared_legacy_ids or declared_current_ids))
        or any(not item.startswith("source/har/") for item in role_har_ids)
    ):
        raise ProviderLedgerError(
            "Quantbase account activity capture artifact set is incomplete"
        )
    if role_har_ids:
        capture_ids = role_har_ids
    else:
        capture_ids = legacy_capture_ids if declared_legacy_ids else current_capture_ids
    artifact_ids = (csv_artifact_id, *capture_ids)

    account_id = _CSV_FACT_ACCOUNT[_QUANTBASE]
    if known_accounts != {account_id}:
        raise ProviderLedgerError("Quantbase account activity account scope differs")
    run_id = _run_id(
        _object(catalog.get("legacy_lineage"), "quantbase.legacy_lineage").get(
            "run_id"
        ),
        "quantbase.legacy_lineage.run_id",
    )
    run_root = root / "source-runs" / run_id / "artifacts"
    if retired is not None:
        # The published ledger must have read this exact Quantbase generation, which pins
        # the recordings and the CSV by hash; every file that still exists must match.
        if (
            not role_har_ids
            or retired["quantbase_manifest_sha256"]
            != hashlib.sha256(manifest.to_json_bytes()).hexdigest()
            or retired["claim"]["source_artifact_ids"] != sorted(artifact_ids)
        ):
            raise ProviderLedgerError("Quantbase retired capture differs")
        for artifact_id in artifact_ids:
            relative = Path(artifact_id.removeprefix("source/"))
            if artifact_id in role_har_ids and not (run_root / relative).exists():
                continue
            _verify_hash(
                _exact_file(run_root, relative, "Quantbase account activity capture"),
                _find_manifest_artifact(manifest, artifact_id, "Quantbase HAR").sha256,
                "Quantbase account activity capture",
            )
        return {account_id: dict(retired["claim"])}
    verified: dict[str, dict[str, Any]] = {}
    contents: dict[str, bytes] = {}
    artifacts: dict[str, Any] = {}
    current_record_count: int | None = None
    for artifact_id in artifact_ids:
        artifact = _find_manifest_artifact(
            manifest, artifact_id, "Quantbase account activity capture"
        )
        relative = Path(artifact_id.removeprefix("source/"))
        path = _exact_file(run_root, relative, "Quantbase account activity capture")
        try:
            content = path.read_bytes()
        except OSError as exc:
            raise ProviderLedgerError(
                "Quantbase account activity capture is not readable"
            ) from exc
        if hashlib.sha256(content).hexdigest() != artifact.sha256:
            raise ProviderLedgerError("Quantbase account activity capture hash differs")
        contents[artifact_id] = content
        artifacts[artifact_id] = artifact

    for artifact_id in capture_ids:
        try:
            value = json.loads(contents[artifact_id].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProviderLedgerError(
                "Quantbase account activity capture is not readable JSON"
            ) from exc
        if not isinstance(value, dict):
            raise ProviderLedgerError(
                "Quantbase account activity capture must be an object"
            )
        verified[artifact_id] = value

    if capture_ids == legacy_capture_ids:
        har_id, response_id = legacy_capture_ids
        matches = _quantbase_har_activity_entries(verified[har_id])
        if len(matches) != 1:
            raise ProviderLedgerError(
                "Quantbase account activity HAR request is missing or ambiguous"
            )
        match = matches[0]
        capture_observed_at = _quantbase_capture_time(match)
        if (
            capture_observed_at.tzinfo is None
            or capture_observed_at.utcoffset() is None
            or capture_observed_at.date() != manifest.as_of_date
        ):
            raise ProviderLedgerError("Quantbase account activity capture date differs")

        har_response = _quantbase_har_response(match)
        captured_response = verified[response_id]
        if har_response != captured_response:
            raise ProviderLedgerError(
                "Quantbase account activity response differs from HAR"
            )
    elif role_har_ids:
        # Role-driven proof: the declared native HAR(s) are the only source, so a
        # capture of any file name or date is proved the same way. The response is
        # read from the HAR itself; the capture may be later than the cutoff but
        # never earlier.
        matches = [
            entry
            for har_id in role_har_ids
            for entry in _quantbase_har_activity_entries(verified[har_id])
        ]
        if len(matches) != 1:
            raise ProviderLedgerError(
                "Quantbase account activity HAR request is missing or ambiguous"
            )
        capture_observed_at = _quantbase_capture_time(matches[0])
        if (
            capture_observed_at.tzinfo is None
            or capture_observed_at.utcoffset() is None
            or capture_observed_at.date() < manifest.as_of_date
        ):
            raise ProviderLedgerError("Quantbase account activity capture date differs")
        captured_response = _quantbase_har_response(matches[0])
        if not isinstance(captured_response, Mapping):
            raise ProviderLedgerError(
                "Quantbase account activity response shape differs"
            )
    else:
        proof_id, response_id = current_capture_ids
        proof = verified[proof_id]
        request = proof.get("request")
        receipt = proof.get("response")
        record_count = (
            receipt.get("record_count") if isinstance(receipt, Mapping) else None
        )
        if (
            artifacts[proof_id].schema_name
            != "quantbase-account-activity-request-proof"
            or artifacts[proof_id].schema_version != "1"
            or artifacts[response_id].schema_name
            != "quantbase-account-activity-response"
            or artifacts[response_id].schema_version != "1"
            or proof.get("schema_version") != 1
            or proof.get("provider_id") != "quantbase"
            or proof.get("capture_kind") != "EXECUTED_READ_ONLY_REQUEST"
            or not isinstance(request, Mapping)
            or not isinstance(receipt, Mapping)
            or not isinstance(proof.get("source_receipt"), Mapping)
            or not isinstance(proof.get("execution_provenance"), Mapping)
        ):
            raise ProviderLedgerError(
                "Quantbase account activity request proof differs"
            )
        if (
            request.get("method") != "GET"
            or request.get("scheme") != "https"
            or request.get("host") != "qbapi3.com"
            or request.get("path_template")
            != "/api/users/{selected}/accounts/activity/"
            or request.get("query_string") != []
            or request.get("body_present") is not False
            or receipt.get("http_status") != 200
            or not isinstance(receipt.get("size_bytes"), int)
            or isinstance(receipt.get("size_bytes"), bool)
            or not isinstance(record_count, int)
            or isinstance(record_count, bool)
        ):
            raise ProviderLedgerError(
                "Quantbase account activity request proof differs"
            )
        try:
            capture_observed_at = datetime.fromisoformat(
                _text(
                    proof.get("capture_observed_at"),
                    "Quantbase account activity capture_observed_at",
                ).replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ProviderLedgerError(
                "Quantbase account activity capture time is invalid"
            ) from exc
        if (
            capture_observed_at.tzinfo is None
            or capture_observed_at.utcoffset() is None
            or capture_observed_at.date() != manifest.as_of_date
        ):
            raise ProviderLedgerError("Quantbase account activity capture date differs")
        response_content = contents[response_id]
        if receipt.get("sha256") != hashlib.sha256(
            response_content
        ).hexdigest() or receipt.get("size_bytes") != len(response_content):
            raise ProviderLedgerError(
                "Quantbase account activity request proof differs"
            )
        current_record_count = record_count
        captured_response = verified[response_id]
    if set(captured_response) != {"data"} or not isinstance(
        captured_response["data"], list
    ):
        raise ProviderLedgerError("Quantbase account activity response shape differs")
    response_rows = captured_response["data"]
    if not response_rows:
        raise ProviderLedgerError("Quantbase account activity response is empty")
    if capture_ids == current_capture_ids and current_record_count != len(
        response_rows
    ):
        raise ProviderLedgerError("Quantbase account activity request proof differs")

    normalized: list[tuple[str, Mapping[str, Any]]] = []
    fields = {"activity_type"}
    observed_times: list[datetime] = []
    timestamp_fields = (
        "time",
        "date",
        "completed_at",
        "filled_at",
        "created_at",
        "submitted_at",
        "updated_at",
        "canceled_at",
    )
    for index, response_row in enumerate(response_rows):
        if not isinstance(response_row, Mapping) or not isinstance(
            response_row.get("type"), str
        ):
            raise ProviderLedgerError(
                f"Quantbase account activity row {index} shape differs"
            )
        item = response_row.get("item")
        if not isinstance(item, Mapping) or any(
            not isinstance(field, str) for field in item
        ):
            raise ProviderLedgerError(
                f"Quantbase account activity row {index} item differs"
            )
        row_times: list[datetime] = []
        for field in timestamp_fields:
            raw_timestamp = item.get(field)
            if raw_timestamp is None or raw_timestamp == "":
                continue
            if not isinstance(raw_timestamp, str):
                raise ProviderLedgerError(
                    "Quantbase account activity timestamp is invalid"
                )
            try:
                parsed_timestamp = datetime.fromisoformat(
                    raw_timestamp.replace("Z", "+00:00")
                )
            except ValueError as exc:
                raise ProviderLedgerError(
                    "Quantbase account activity timestamp is invalid"
                ) from exc
            if (
                parsed_timestamp.tzinfo is None
                or parsed_timestamp.utcoffset() is None
                or parsed_timestamp > capture_observed_at
            ):
                raise ProviderLedgerError(
                    "Quantbase account activity timestamp is invalid"
                )
            row_times.append(parsed_timestamp)
        if role_har_ids and row_times and max(row_times).date() > manifest.as_of_date:
            # Later source evidence is preserved in the HAR, but a post-cutoff
            # observation is not part of the generation (repository policy).
            continue
        fields.update(item)
        observed_times.extend(row_times)
        normalized.append((response_row["type"], item))
    if not observed_times:
        raise ProviderLedgerError("Quantbase account activity date coverage is empty")

    try:
        csv_text = contents[artifact_ids[0]].decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ProviderLedgerError(
            "Quantbase account activity CSV is not readable UTF-8"
        ) from exc
    try:
        csv_rows = list(csv.reader(io.StringIO(csv_text, newline=""), strict=True))
    except csv.Error as exc:
        raise ProviderLedgerError("Quantbase account activity CSV is invalid") from exc
    # A native HAR may carry provider fields the converter's schema drops (allow-provider-drift
    # ignores extras). Exactly the named bookkeeping fields, and only while every captured
    # value is null, may be absent from the CSV; any other dropped field, or a dropped value,
    # still refuses.
    tolerated = {
        name
        for name in fields - set(csv_rows[0] if csv_rows else ())
        if role_har_ids
        and name in _QUANTBASE_NULL_DRIFT_FIELDS
        and all(item.get(name) is None for _, item in normalized)
    }
    if (
        not csv_rows
        or len(csv_rows[0]) != len(set(csv_rows[0]))
        or (
            not fields - tolerated <= set(csv_rows[0])
            if role_har_ids
            else set(csv_rows[0]) != fields
        )
    ):
        raise ProviderLedgerError(
            "Quantbase account activity CSV differs from captured response"
        )
    header = csv_rows[0]
    expected_rows = [
        [
            _quantbase_csv_cell(
                activity_type if field == "activity_type" else item.get(field)
            )
            for field in header
        ]
        for activity_type, item in normalized
    ]
    if csv_rows[1:] != expected_rows:
        raise ProviderLedgerError(
            "Quantbase account activity CSV differs from captured response"
        )

    return {
        account_id: {
            "capture_observed_at": capture_observed_at.isoformat(),
            "effective_end": (
                manifest.as_of_date if role_har_ids else capture_observed_at.date()
            ).isoformat(),
            "effective_start": min(observed_times).date().isoformat(),
            "record_count": len(normalized) if role_har_ids else len(response_rows),
            "source_artifact_ids": sorted(artifact_ids),
        }
    }


_MATRIXPORT_MAX_CAPTURE_LAG_DAYS = 3


def _matrixport_flow_coverage(
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    known_accounts: set[str],
) -> dict[str, dict[str, Any]]:
    """Prove the retained wallet history through its observed boundary."""

    artifact_ids = (
        "csv/coverage.csv",
        "csv/wallet_currency_dispositions.csv",
        "csv/wallet_deposits.csv",
        "reports/request_manifest.jsonl",
    )
    declared_artifact_ids = {artifact.artifact_id for artifact in manifest.artifacts}
    if artifact_ids[0] not in declared_artifact_ids:
        return {}
    if not set(artifact_ids).issubset(declared_artifact_ids):
        raise ProviderLedgerError(
            "Matrixport wallet history capture artifact set is incomplete"
        )

    account_id = _CSV_FACT_ACCOUNT[_MATRIXPORT]
    if known_accounts != {account_id}:
        raise ProviderLedgerError("Matrixport wallet history account scope differs")
    source_run_id = _run_id(catalog.get("source_run_id"), "matrixport.source_run_id")
    run_root = root / "output" / source_run_id
    verified_paths: dict[str, Path] = {}
    for artifact_id in artifact_ids:
        artifact = _find_manifest_artifact(
            manifest, artifact_id, "Matrixport wallet history capture"
        )
        path = _exact_file(
            run_root, Path(artifact_id), "Matrixport wallet history capture"
        )
        _verify_hash(path, artifact.sha256, "Matrixport wallet history capture")
        verified_paths[artifact_id] = path

    coverage_rows = _read_csv_rows(
        verified_paths[artifact_ids[0]],
        {"details_json", "endpoint", "status", "terminal_reason", "updated_at_utc"},
        "Matrixport wallet coverage",
    )
    endpoint_counts: dict[str, int | None] = {
        "GET https://mapi.matrixport.com/mapi/v1/wallet/deposits": None,
        "GET https://mapi.matrixport.com/mapi/v1/wallet/withdrawals": None,
    }
    capture_times: list[datetime] = []
    for endpoint in endpoint_counts:
        matches = [row for row in coverage_rows if row.get("endpoint") == endpoint]
        if len(matches) != 1:
            raise ProviderLedgerError(
                "Matrixport wallet coverage endpoint is missing or ambiguous"
            )
        row = matches[0]
        if (
            row.get("status") != "complete_to_observed_boundary"
            or row.get("terminal_reason")
            != "structured_parameter_rejections_dispositioned"
        ):
            raise ProviderLedgerError(
                "Matrixport wallet history coverage is incomplete"
            )
        try:
            details = json.loads(row["details_json"])
        except json.JSONDecodeError as exc:
            raise ProviderLedgerError(
                "Matrixport wallet coverage details are not JSON"
            ) from exc
        raw_rows = details.get("raw_rows") if isinstance(details, Mapping) else None
        if not isinstance(raw_rows, int) or isinstance(raw_rows, bool) or raw_rows < 0:
            raise ProviderLedgerError("Matrixport wallet coverage count is invalid")
        endpoint_counts[endpoint] = raw_rows
        try:
            capture_time = datetime.fromisoformat(
                _text(
                    row.get("updated_at_utc"),
                    "Matrixport wallet coverage updated_at_utc",
                ).replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ProviderLedgerError(
                "Matrixport wallet coverage time is invalid"
            ) from exc
        if (
            capture_time.tzinfo is None
            or capture_time.utcoffset() is None
            or capture_time.utcoffset() != timedelta(0)
        ):
            raise ProviderLedgerError("Matrixport wallet coverage time is not UTC")
        capture_times.append(capture_time)

    wallet_rows = _read_csv_rows(
        verified_paths[artifact_ids[2]],
        {"created_at_utc", "state", "transaction_id"},
        "Matrixport wallet deposits",
    )
    deposit_times: list[datetime] = []
    for row in wallet_rows:
        if str(row.get("state") or "").lower() not in {
            "completed",
            "confirmed",
            "success",
        }:
            raise ProviderLedgerError(
                "Matrixport wallet deposits contain a non-confirmed row"
            )
        _text(row.get("transaction_id"), "Matrixport wallet transaction_id")
        try:
            event_time = datetime.fromisoformat(
                _text(
                    row.get("created_at_utc"),
                    "Matrixport wallet created_at_utc",
                ).replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ProviderLedgerError(
                "Matrixport wallet deposit time is invalid"
            ) from exc
        if (
            event_time.tzinfo is None
            or event_time.utcoffset() is None
            or event_time.utcoffset() != timedelta(0)
        ):
            raise ProviderLedgerError("Matrixport wallet deposit time is not UTC")
        deposit_times.append(event_time)

    deposit_count = endpoint_counts[
        "GET https://mapi.matrixport.com/mapi/v1/wallet/deposits"
    ]
    withdrawal_count = endpoint_counts[
        "GET https://mapi.matrixport.com/mapi/v1/wallet/withdrawals"
    ]
    if deposit_count != len(wallet_rows) or withdrawal_count != 0:
        raise ProviderLedgerError("Matrixport wallet history count differs")
    if not deposit_times:
        raise ProviderLedgerError("Matrixport wallet history date coverage is empty")

    observed_boundary = _day(
        catalog.get("observed_boundary_date"),
        "matrixport observed_boundary_date",
    )
    capture_observed_at = max(capture_times)
    # The history endpoints end at the run window (the cutoff day), so a capture made up to
    # three days after that day (a Friday cutoff pulled through Monday) still observed every
    # row up to the boundary; one made before the boundary day, or later, did not.
    if not (
        observed_boundary
        <= capture_observed_at.date()
        <= observed_boundary + timedelta(days=_MATRIXPORT_MAX_CAPTURE_LAG_DAYS)
    ):
        raise ProviderLedgerError("Matrixport wallet coverage boundary differs")
    if max(deposit_times) > capture_observed_at:
        raise ProviderLedgerError("Matrixport wallet deposit postdates its capture")
    return {
        account_id: {
            "capture_observed_at": capture_observed_at.isoformat(),
            "effective_end": observed_boundary.isoformat(),
            "effective_start": min(deposit_times).date().isoformat(),
            "record_count": len(wallet_rows),
            "source_artifact_ids": sorted(artifact_ids),
        }
    }


_MATRIXPORT_TRADE_RECORD_ENDPOINT: Final = (
    "GET https://mapi.matrixport.com/strategy/api/v2/user/trade_record"
)
_MATRIXPORT_TRADE_RECORD_PATH: Final = "/strategy/api/v2/user/trade_record"
# MX-1(b): only a natural list terminal proves the list was read to its end.
_MATRIXPORT_LIST_TERMINALS: Final = frozenset(
    {"empty_page", "short_page", "no_next_id"}
)
# The trade_record list is windowed by start_time/end_time in epoch ms.
_MS_PER_DAY: Final = 86_400_000


def _matrixport_anchor_coverage(
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    root: Path,
    known_accounts: set[str],
) -> dict[str, dict[str, Any]]:
    """Prove the robuxio capital-anchor boundary through the trade_record chain.

    Q1-F (owner ruling 2026-10-10): the incremental run's coverage and request
    manifest are pinned in the generation; the base run it copies forward is
    named by run id only, so its coverage.csv, request_manifest.csv and
    strategy_trades.csv are hash-pinned declared inputs under the catalog's
    ``anchor_coverage`` block.  MX-1 requires a complete status, a natural
    list terminal, request windows whose end reaches the claimed boundary,
    and windows that tile back to epoch with no gap.  MX-2: the chain must
    contain exactly one subscription and no redemption.
    """

    account_id = _CSV_FACT_ACCOUNT[_MATRIXPORT]
    if known_accounts != {account_id}:
        raise ProviderLedgerError("Matrixport anchor coverage account scope differs")

    source_run_id = _run_id(catalog.get("source_run_id"), "matrixport.source_run_id")
    inc_root = root / "output" / source_run_id

    block = _object(catalog.get("anchor_coverage"), "matrixport anchor_coverage")
    base_run_id = _run_id(
        block.get("base_run_id"), "matrixport anchor_coverage.base_run_id"
    )
    base_run_end_ms = block.get("base_run_end_ms")
    if (
        not isinstance(base_run_end_ms, int)
        or isinstance(base_run_end_ms, bool)
        or base_run_end_ms <= 0
    ):
        raise ProviderLedgerError(
            "matrixport anchor_coverage.base_run_end_ms is invalid"
        )
    # The base capture is resolved through the generation-time-validated
    # base_run_root recorded in the catalog: the retained layout does not
    # co-locate the base and incremental runs under one provider root.
    base_root_text = _text(
        block.get("base_run_root"), "matrixport anchor_coverage.base_run_root"
    )
    base_root = Path(base_root_text)
    if (
        not base_root.is_absolute()
        or base_root.is_symlink()
        or base_root.name != base_run_id
    ):
        raise ProviderLedgerError("matrixport anchor_coverage.base_run_root is invalid")

    def _load_window(
        run_root: Path,
        coverage_artifact: str,
        trades_artifact: str,
        *,
        pins: Mapping[str, Any] | None,
        name: str,
    ) -> tuple[dict[str, Any], list[dict[str, str]]]:
        coverage_path = _exact_file(
            run_root, Path(coverage_artifact), f"{name} coverage"
        )
        trades_path = _exact_file(
            run_root, Path(trades_artifact), f"{name} strategy trades"
        )
        if pins is None:
            for artifact_id, path in (
                (coverage_artifact, coverage_path),
                (trades_artifact, trades_path),
            ):
                artifact = _find_manifest_artifact(manifest, artifact_id, name)
                _verify_hash(path, artifact.sha256, name)
        else:
            pin_map = _object(pins.get("artifacts"), f"{name} pins")
            for artifact_id, path in (
                (coverage_artifact, coverage_path),
                (trades_artifact, trades_path),
            ):
                if artifact_id not in pin_map:
                    raise ProviderLedgerError(
                        f"{name} pin for {artifact_id} is missing"
                    )
                _verify_hash(path, pin_map[artifact_id], name)

        coverage_rows = _read_csv_rows(
            coverage_path,
            {"details_json", "endpoint", "status", "terminal_reason"},
            f"{name} coverage",
        )
        matches = [
            row
            for row in coverage_rows
            if row.get("endpoint") == _MATRIXPORT_TRADE_RECORD_ENDPOINT
        ]
        if len(matches) != 1:
            raise ProviderLedgerError(
                f"{name} trade_record coverage is missing or ambiguous"
            )
        row = matches[0]
        if row.get("status") != "complete_to_observed_boundary":
            raise ProviderLedgerError(f"{name} trade_record coverage is incomplete")
        terminal = row.get("terminal_reason")
        if terminal not in _MATRIXPORT_LIST_TERMINALS:
            raise ProviderLedgerError(
                f"{name} trade_record terminal {terminal!r} is not a natural list terminal"
            )
        try:
            details = json.loads(row["details_json"])
        except json.JSONDecodeError as exc:
            raise ProviderLedgerError(
                f"{name} trade_record coverage details are not JSON"
            ) from exc
        raw_rows = details.get("raw_rows") if isinstance(details, Mapping) else None
        if not isinstance(raw_rows, int) or isinstance(raw_rows, bool) or raw_rows < 0:
            raise ProviderLedgerError(f"{name} trade_record coverage count is invalid")

        trades = _read_csv_rows(
            trades_path,
            {"order_id", "order_type", "time_stamp_utc"},
            f"{name} strategy trades",
        )
        return ({"terminal": terminal, "raw_rows": raw_rows}, trades)

    def _read_base_requests(
        path: Path, pin: object, name: str
    ) -> list[tuple[int, int]]:
        _verify_hash(path, pin, name)
        rows = _read_csv_rows(
            path,
            {"path", "safe_params", "page_terminal_reason"},
            name,
        )
        windows: list[tuple[int, int]] = []
        for row in rows:
            if row.get("path") != _MATRIXPORT_TRADE_RECORD_PATH:
                continue
            try:
                params = json.loads(row["safe_params"])
            except json.JSONDecodeError as exc:
                raise ProviderLedgerError(
                    f"{name} trade_record request params are not JSON"
                ) from exc
            start = params.get("start_time")
            end = params.get("end_time")
            if (
                not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or isinstance(end, bool)
                or start < 0
                or end < start
            ):
                raise ProviderLedgerError(
                    f"{name} trade_record request window is invalid"
                )
            windows.append((start, end))
        return windows

    def _read_inc_requests(path: Path, name: str) -> list[tuple[int, int]]:
        artifact = _find_manifest_artifact(
            manifest, "reports/request_manifest.jsonl", name
        )
        _verify_hash(path, artifact.sha256, name)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ProviderLedgerError(f"{name} is not readable UTF-8") from exc
        windows = []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ProviderLedgerError(f"{name} request line is not JSON") from exc
            if not isinstance(row, Mapping):
                raise ProviderLedgerError(f"{name} request line is not an object")
            if row.get("path") != _MATRIXPORT_TRADE_RECORD_PATH:
                continue
            try:
                params = json.loads(
                    _text(row.get("safe_params"), f"{name} safe_params")
                )
            except json.JSONDecodeError as exc:
                raise ProviderLedgerError(
                    f"{name} trade_record request params are not JSON"
                ) from exc
            start = params.get("start_time")
            end = params.get("end_time")
            if (
                not isinstance(start, int)
                or isinstance(start, bool)
                or not isinstance(end, int)
                or isinstance(end, bool)
                or start < 0
                or end < start
            ):
                raise ProviderLedgerError(
                    f"{name} trade_record request window is invalid"
                )
            windows.append((start, end))
        return windows

    def _require_tiled(windows: list[tuple[int, int]], name: str) -> None:
        """MX-1 tiling: sorted successive starts must never pass the running
        max end, so an internal hole between disjoint windows fails closed."""
        running_end: int | None = None
        for start, end in sorted(windows):
            if running_end is not None and start > running_end:
                raise ProviderLedgerError(
                    f"{name} trade_record request windows leave a gap"
                )
            running_end = end if running_end is None else max(running_end, end)

    # Base window: hash-pinned declared inputs, never a bare run id.
    base_coverage, base_trades = _load_window(
        base_root,
        "csv/coverage.csv",
        "csv/strategy_trades.csv",
        pins=block,
        name="Matrixport anchor base capture",
    )
    base_request_path = _exact_file(
        base_root,
        Path("csv/request_manifest.csv"),
        "Matrixport anchor base capture request manifest",
    )
    base_pin_map = _object(block.get("artifacts"), "matrixport anchor_coverage pins")
    if "csv/request_manifest.csv" not in base_pin_map:
        raise ProviderLedgerError(
            "matrixport anchor_coverage pin for csv/request_manifest.csv is missing"
        )
    base_windows = _read_base_requests(
        base_request_path,
        base_pin_map["csv/request_manifest.csv"],
        "Matrixport anchor base capture request manifest",
    )

    # Incremental window: pinned by the generation manifest itself.
    inc_coverage, inc_trades = _load_window(
        inc_root,
        "csv/coverage.csv",
        "csv/strategy_trades.csv",
        pins=None,
        name="Matrixport anchor incremental capture",
    )
    inc_windows = _read_inc_requests(
        _exact_file(
            inc_root,
            Path("reports/request_manifest.jsonl"),
            "Matrixport anchor incremental capture request manifest",
        ),
        "Matrixport anchor incremental capture request manifest",
    )

    # The lineage row must bind this generation to the pinned base run.
    lineage_artifact = _find_manifest_artifact(
        manifest, "csv/incremental_lineage.csv", "Matrixport anchor lineage"
    )
    lineage_path = _exact_file(
        inc_root, Path("csv/incremental_lineage.csv"), "Matrixport anchor lineage"
    )
    _verify_hash(lineage_path, lineage_artifact.sha256, "Matrixport anchor lineage")
    lineage_rows = _read_csv_rows(
        lineage_path,
        {"base_run_id", "base_run_end_ms"},
        "Matrixport anchor lineage",
    )
    if len(lineage_rows) != 1:
        raise ProviderLedgerError("Matrixport anchor lineage is missing or ambiguous")
    (lineage_row,) = lineage_rows
    if (
        _run_id(lineage_row.get("base_run_id"), "Matrixport anchor lineage base_run_id")
        != base_run_id
    ):
        raise ProviderLedgerError("Matrixport anchor lineage base_run_id differs")
    try:
        lineage_end_ms = int(lineage_row["base_run_end_ms"])
    except (TypeError, ValueError) as exc:
        raise ProviderLedgerError(
            "Matrixport anchor lineage base_run_end_ms is invalid"
        ) from exc
    if lineage_end_ms != base_run_end_ms:
        raise ProviderLedgerError("Matrixport anchor lineage base_run_end_ms differs")

    # MX-1(c): the base requests must run from epoch to the declared base end.
    if not base_windows:
        raise ProviderLedgerError(
            "Matrixport anchor base capture has no trade_record request"
        )
    _require_tiled(base_windows, "Matrixport anchor base capture")
    if min(start for start, _ in base_windows) != 0:
        raise ProviderLedgerError(
            "Matrixport anchor base capture does not start at epoch"
        )
    if max(end for _, end in base_windows) < base_run_end_ms:
        raise ProviderLedgerError(
            "Matrixport anchor base capture ends before its declared base_run_end_ms"
        )
    if base_coverage["raw_rows"] != len(base_trades):
        raise ProviderLedgerError("Matrixport anchor base capture trade count differs")

    # MX-1(d): the incremental window must tile onto the base with no gap.
    if not inc_windows:
        raise ProviderLedgerError(
            "Matrixport anchor incremental capture has no trade_record request"
        )
    _require_tiled(inc_windows, "Matrixport anchor incremental capture")
    inc_start = min(start for start, _ in inc_windows)
    inc_end = max(end for _, end in inc_windows)
    if inc_start > base_run_end_ms:
        raise ProviderLedgerError(
            "Matrixport anchor windows leave a gap between the base and incremental runs"
        )
    # The incremental stages the copy-forward chain state: rows restated from
    # the 30d overlap are already counted by the base, so raw_rows balances
    # against the rows this run's window contributes for the first time.
    base_order_ids = {
        _text(trade.get("order_id"), "Matrixport anchor trade order_id")
        for trade in base_trades
    }
    inc_new_rows = sum(
        1
        for trade in inc_trades
        if _text(trade.get("order_id"), "Matrixport anchor trade order_id")
        not in base_order_ids
    )
    if inc_coverage["raw_rows"] != inc_new_rows:
        raise ProviderLedgerError(
            "Matrixport anchor incremental capture trade count differs"
        )

    # MX-2: exactly one subscription, no redemption, across the tiled window.
    all_trades = [*base_trades, *inc_trades]
    seen_order_types: dict[str, str] = {}
    subscriptions: list[dict[str, str]] = []
    for trade in all_trades:
        order_id = _text(trade.get("order_id"), "Matrixport anchor trade order_id")
        order_type = str(trade.get("order_type") or "").strip()
        first_type = seen_order_types.get(order_id)
        if first_type is not None:
            # The 30d overlap may restate a row, but a duplicate order_id
            # whose order_type contradicts the first sighting fails closed.
            if order_type != first_type:
                raise ProviderLedgerError(
                    "Matrixport anchor window carries a contradictory order_type"
                )
            continue
        seen_order_types[order_id] = order_type
        if order_type == "1":
            subscriptions.append(trade)
        elif order_type == "2":
            raise ProviderLedgerError("Matrixport anchor window contains a redemption")
        else:
            raise ProviderLedgerError(
                "Matrixport anchor window carries an unknown order_type"
            )
    if len(subscriptions) != 1:
        raise ProviderLedgerError(
            "Matrixport anchor window must contain exactly one subscription"
        )
    try:
        first_event = datetime.fromisoformat(
            _text(
                subscriptions[0].get("time_stamp_utc"),
                "Matrixport anchor subscription time",
            ).replace("Z", "+00:00")
        ).date()
    except ValueError as exc:
        raise ProviderLedgerError(
            "Matrixport anchor subscription time must be an ISO timestamp"
        ) from exc

    boundary = datetime.fromtimestamp(inc_end / 1000, tz=timezone.utc).date()
    # MX-1(d): the window-derived boundary is not self-authenticating.  It
    # must equal the catalog's declared observed boundary — shortfall
    # silently shortens the anchor admission, overshoot over-claims coverage
    # past any observation (mirrors _matrixport_flow_coverage).
    observed_boundary = _day(
        catalog.get("observed_boundary_date"),
        "matrixport observed_boundary_date",
    )
    if boundary != observed_boundary:
        raise ProviderLedgerError(
            "Matrixport anchor window boundary differs from the declared boundary"
        )
    return {
        account_id: {
            "effective_end": boundary.isoformat(),
            "effective_start": first_event.isoformat(),
            "record_count": len(seen_order_types),
            "source_artifact_ids": [
                f"{base_run_id}/csv/coverage.csv",
                f"{base_run_id}/csv/request_manifest.csv",
                f"{base_run_id}/csv/strategy_trades.csv",
                "csv/coverage.csv",
                "csv/incremental_lineage.csv",
                "csv/strategy_trades.csv",
                "reports/request_manifest.jsonl",
            ],
        }
    }


def _ibkr_flow_coverage(
    catalog: Mapping[str, Any],
    known_accounts: set[str],
    *,
    required_accounts: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    matches = [
        item
        for item in _objects(catalog.get("fact_coverage"), "IBKR fact coverage")
        if item.get("fact_type") == "FLEX_FINALIZED_HISTORY"
    ]
    if len(matches) != 1:
        raise ProviderLedgerError("IBKR finalized history coverage is missing")
    history = matches[0]
    _strict(
        history,
        {"accounts", "calendar", "fact_type", "known_gaps", "status"},
        "IBKR finalized history coverage",
    )
    scoped = required_accounts is not None
    requested_accounts = required_accounts if required_accounts is not None else set()
    if history["calendar"] != "WEEKDAY_SOURCE_CALENDAR":
        if scoped:
            raise ProviderLedgerError("IBKR finalized history unknown calendar")
        raise ProviderLedgerError("IBKR finalized history coverage is incomplete")
    if not isinstance(history["known_gaps"], list) or any(
        not isinstance(item, str) or not item for item in history["known_gaps"]
    ):
        raise ProviderLedgerError("IBKR finalized history known gaps are invalid")
    if scoped:
        if not requested_accounts.issubset(known_accounts):
            raise ProviderLedgerError(
                "IBKR finalized history unknown requested account"
            )
    elif (
        history["status"] != "COMPLETE_WITHIN_DECLARED_BOUNDARY"
        or history["known_gaps"] != []
    ):
        raise ProviderLedgerError("IBKR finalized history coverage is incomplete")
    if history["status"] not in {
        "COMPLETE_WITHIN_DECLARED_BOUNDARY",
        "PARTIAL",
    }:
        raise ProviderLedgerError("IBKR finalized history status is invalid")
    result: dict[str, dict[str, Any]] = {}
    seen_accounts: set[str] = set()
    for raw_account in _objects(history["accounts"], "IBKR coverage accounts"):
        _strict(
            raw_account,
            {"account_id", "intervals", "statement_count"},
            "IBKR coverage account",
        )
        account_id = _text(raw_account["account_id"], "IBKR coverage account_id")
        if account_id not in known_accounts:
            raise ProviderLedgerError("IBKR finalized history account scope differs")
        if account_id in seen_accounts:
            if scoped:
                raise ProviderLedgerError("IBKR finalized history duplicate account")
            raise ProviderLedgerError("IBKR finalized history account scope differs")
        seen_accounts.add(account_id)
        statement_count = raw_account["statement_count"]
        if (
            not isinstance(statement_count, int)
            or isinstance(statement_count, bool)
            or statement_count < 1
        ):
            raise ProviderLedgerError("IBKR finalized history count is invalid")
        intervals = _objects(raw_account["intervals"], "IBKR coverage intervals")
        if not intervals:
            raise ProviderLedgerError("IBKR finalized history malformed interval")
        if (not scoped or account_id in requested_accounts) and len(intervals) != 1:
            raise ProviderLedgerError("IBKR finalized history is not contiguous")
        parsed_intervals: list[tuple[date, date, list[str]]] = []
        for interval in intervals:
            try:
                _strict(
                    interval,
                    {"effective_end", "effective_start", "source_artifact_ids"},
                    "IBKR coverage interval",
                )
                start = _day(interval["effective_start"], "IBKR flow coverage start")
                end = _day(interval["effective_end"], "IBKR flow coverage end")
            except (ProviderLedgerError, TypeError, ValueError) as exc:
                if scoped:
                    raise ProviderLedgerError(
                        "IBKR finalized history malformed interval"
                    ) from exc
                raise
            artifact_ids = interval["source_artifact_ids"]
            if (
                start > end
                or not isinstance(artifact_ids, list)
                or not artifact_ids
                or any(not isinstance(item, str) or not item for item in artifact_ids)
                or len(set(artifact_ids)) != len(artifact_ids)
            ):
                if scoped:
                    raise ProviderLedgerError(
                        "IBKR finalized history malformed interval"
                    )
                raise ProviderLedgerError("IBKR finalized history interval is invalid")
            parsed_intervals.append((start, end, list(artifact_ids)))
        if scoped and account_id not in requested_accounts:
            continue
        start, end, artifact_ids = parsed_intervals[0]
        result[account_id] = {
            "calendar": "WEEKDAY_SOURCE_CALENDAR",
            "effective_end": end.isoformat(),
            "effective_start": start.isoformat(),
            "source_artifact_ids": artifact_ids,
            "statement_count": statement_count,
        }
    if scoped:
        if set(result) != requested_accounts:
            raise ProviderLedgerError(
                "IBKR finalized history missing requested account"
            )
    elif set(result) != known_accounts:
        raise ProviderLedgerError("IBKR finalized history account scope differs")
    return result


def _schwab_flow_coverage(
    catalog: Mapping[str, Any], known_accounts: set[str]
) -> dict[str, dict[str, Any]]:
    raw_coverage = catalog.get("coverage")
    if raw_coverage is None:
        return {}
    coverage = _object(raw_coverage, "schwab coverage")
    raw_history = coverage.get("transaction_history")
    if raw_history is None:
        return {}
    history = _object(raw_history, "schwab transaction history coverage")
    _strict(
        history,
        {
            "accounts",
            "complete_through",
            "requested_interval",
            "source_manifest_sha256",
            "terminal_observed_at",
        },
        "schwab transaction history coverage",
    )
    if history["requested_interval"] != "ALL_AVAILABLE_HISTORY":
        raise ProviderLedgerError("Schwab transaction history interval is unsupported")
    manifest_sha256 = _run_id(
        history["source_manifest_sha256"],
        "Schwab transaction history manifest sha256",
    )
    complete_through = _day(
        history["complete_through"], "Schwab transaction history complete_through"
    )
    try:
        terminal_observed_at = datetime.fromisoformat(
            _text(
                history["terminal_observed_at"],
                "Schwab transaction history observed_at",
            )
        )
    except ValueError as exc:
        raise ProviderLedgerError(
            "Schwab transaction history observed_at is invalid"
        ) from exc
    if (
        terminal_observed_at.tzinfo is None
        or terminal_observed_at.utcoffset() is None
        or terminal_observed_at.date() != complete_through
    ):
        raise ProviderLedgerError("Schwab transaction history terminal date differs")
    raw_accounts = _object(history["accounts"], "Schwab transaction history accounts")
    if not raw_accounts or not set(raw_accounts).issubset(known_accounts):
        raise ProviderLedgerError("Schwab transaction history account scope differs")
    result: dict[str, dict[str, Any]] = {}
    for account_id, raw_claim in raw_accounts.items():
        claim = _object(raw_claim, "Schwab transaction history account")
        _strict(
            claim,
            {
                "effective_end",
                "effective_start",
                "source_manifest_sha256",
                "terminal_observed_at",
                "transaction_count",
            },
            "Schwab transaction history account",
        )
        start = _day(claim["effective_start"], "Schwab flow coverage start")
        end = _day(claim["effective_end"], "Schwab flow coverage end")
        count = claim["transaction_count"]
        if (
            start > end
            or end != complete_through
            or claim["source_manifest_sha256"] != manifest_sha256
            or claim["terminal_observed_at"] != history["terminal_observed_at"]
            or not isinstance(count, int)
            or isinstance(count, bool)
            or count < 0
        ):
            raise ProviderLedgerError(
                "Schwab transaction history account claim differs"
            )
        result[account_id] = dict(claim)
    return result


def _admissions(
    projections: Mapping[str, Sequence[Mapping[str, Any]]],
    evidence_rows: Sequence[Mapping[str, Any]],
    authoritative_provider_ids: set[str] | None = None,
    authoritative_strategy_ids: set[str] | None = None,
    schwab_flow_coverage: Mapping[str, Mapping[str, Any]] | None = None,
    ibkr_flow_coverage: Mapping[str, Mapping[str, Any]] | None = None,
    quantbase_flow_coverage: Mapping[str, Mapping[str, Any]] | None = None,
    matrixport_flow_coverage: Mapping[str, Mapping[str, Any]] | None = None,
    matrixport_anchor_coverage: Mapping[str, Mapping[str, Any]] | None = None,
    reserve_nav_windows: Mapping[str, Sequence[tuple[date, date, str]]] | None = None,
    unallocated_since: Mapping[str, date] | None = None,
) -> tuple[ProviderFactAdmission, ...]:
    provider_authority = (
        set(_PROVIDER_CATALOGS)
        if authoritative_provider_ids is None
        else authoritative_provider_ids
    )
    strategy_authority = (
        {str(item.get("strategy_id")) for item in evidence_rows}
        if authoritative_strategy_ids is None
        else authoritative_strategy_ids
    )
    admissions: list[ProviderFactAdmission] = []
    provider_flow_coverage = {
        "ibkr": dict(ibkr_flow_coverage or {}),
        "matrixport": dict(matrixport_flow_coverage or {}),
        "quantbase": dict(quantbase_flow_coverage or {}),
        "schwab": dict(schwab_flow_coverage or {}),
    }
    covered_flow_accounts: set[tuple[str, str]] = set()
    by_provider_fact_account: dict[
        tuple[str, str, str, str], list[Mapping[str, Any]]
    ] = defaultdict(list)
    for fact_type, rows in projections.items():
        for row in rows:
            by_provider_fact_account[
                (
                    str(row["provider_id"]),
                    fact_type,
                    str(row["account_id"]),
                    str(row["mapping_status"]),
                )
            ].append(row)
    for (
        provider_id,
        fact_type,
        account_id,
        mapping_status,
    ), rows in by_provider_fact_account.items():
        start, end = _observed_bounds(rows)
        # The Quantbase account-activity capture is one complete API response from which
        # both the flows and the sleeve allocations (capital anchors) are read, so the
        # allocations carry the same capture coverage.  Without that claim an anchor
        # admission ends at the last anchor, and cash that subtracts allocations could not
        # be proven past it.  Matrixport allocations come from subscription_details, whose
        # capture records no observed boundary (coverage.csv carries a completion row
        # "all_discovered_subscription_ids" with empty observed bounds), so they keep
        # their own window.
        # Q1-F: Matrixport sleeve allocations take their coverage from the
        # hash-pinned trade_record list chain (base run + incremental run),
        # proved by _matrixport_anchor_coverage under MX-1/MX-2.  Without that
        # claim the anchor admission ends at the last anchor (2025-12-05) and
        # the robuxio cash line publishes NOT_READY dated 2025-12-05.
        coverage_claim = (
            dict(matrixport_anchor_coverage or {}).get(account_id)
            if fact_type == "capital_anchors" and provider_id == "matrixport"
            else (
                provider_flow_coverage.get(provider_id, {}).get(account_id)
                if fact_type == "flows"
                or (fact_type == "capital_anchors" and provider_id == "quantbase")
                else None
            )
        )
        if coverage_claim is not None:
            coverage_start = _day(
                coverage_claim.get("effective_start"),
                f"{provider_id} flow coverage start",
            )
            coverage_end = _day(
                coverage_claim.get("effective_end"),
                f"{provider_id} flow coverage end",
            )
            admitted_start, admitted_end = start, end
            if provider_id == "ibkr":
                # Flex completeness describes report dates. A cash event can
                # precede its first statement; retain its original event date.
                report_dates = [
                    _day(
                        row.get("nav_recognition_date") or row.get("event_date"),
                        "IBKR flow report date",
                    )
                    for row in rows
                ]
                admitted_start, admitted_end = min(report_dates), max(report_dates)
            if admitted_start < coverage_start or admitted_end > coverage_end:
                messages = {
                    "ibkr": "IBKR flow falls outside finalized history coverage",
                    "matrixport": (
                        "Matrixport flow falls outside terminal history coverage"
                    ),
                    "quantbase": (
                        "Quantbase flow falls outside terminal history coverage"
                    ),
                    "schwab": "Schwab flow falls outside terminal history coverage",
                }
                raise ProviderLedgerError(messages[provider_id])
            start, end = coverage_start, coverage_end
            if mapping_status == "MAPPED" and fact_type == "flows":
                covered_flow_accounts.add((provider_id, account_id))
        coverage_key = (
            "terminal_history_coverage"
            if provider_id in {"matrixport", "quantbase", "schwab"}
            else "finalized_history_coverage"
        )
        base_admission = ProviderFactAdmission(
            provider_id=provider_id,
            fact_type=fact_type,
            evidence_layer=EvidenceLayer.ACCOUNT_LIVE,
            disposition=(
                AdmissionDisposition.AUTHORITATIVE
                if mapping_status == "MAPPED" and provider_id in provider_authority
                else AdmissionDisposition.REFERENCE_ONLY
            ),
            effective_start=start,
            effective_end=end,
            account_id=account_id,
            account_reconciliation_sha256=hashlib.sha256(
                canonical_json_bytes(
                    {
                        "account_id": account_id,
                        "fact_type": fact_type,
                        "provider_id": provider_id,
                        "records": [
                            {
                                "record_id": str(item["record_id"]),
                                "source_record_id": str(
                                    item.get("source_record_id") or ""
                                ),
                            }
                            for item in sorted(
                                rows, key=lambda row: str(row["record_id"])
                            )
                        ],
                        **(
                            {coverage_key: dict(coverage_claim)}
                            if coverage_claim is not None
                            else {}
                        ),
                    }
                )
            ).hexdigest(),
        )
        declared_windows = (
            (reserve_nav_windows or {}).get(account_id)
            if fact_type == "nav_observations" and mapping_status != "MAPPED"
            else None
        )
        if declared_windows:
            # The owner declared this account a RESERVE with admit windows (#900): its NAV
            # is authoritative inside each declared window, proven by the window's closure
            # basis.  Closure windows keep the observed span; a bridge window carries no
            # observations of its own, so it is admitted as declared.
            for w_start, w_end, basis in declared_windows:
                lo, hi = (
                    (w_start, w_end)
                    if basis == "DERIVED_BRIDGE_WITH_CLOSURE"
                    else (max(start, w_start), min(end, w_end))
                )
                if lo <= hi:
                    admissions.append(
                        dataclasses.replace(
                            base_admission,
                            disposition=AdmissionDisposition.AUTHORITATIVE,
                            effective_start=lo,
                            effective_end=hi,
                        )
                    )
        else:
            admissions.append(base_admission)
            # A shut-down strategy's account holds systematic cash that is not yet
            # reallocated: its NAV stays current capital from the day it was released.
            since = (
                (unallocated_since or {}).get(account_id)
                if fact_type == "nav_observations"
                and mapping_status != "MAPPED"
                and provider_id in provider_authority
                else None
            )
            if since is not None and since <= end:
                admissions.append(
                    dataclasses.replace(
                        base_admission,
                        disposition=AdmissionDisposition.AUTHORITATIVE,
                        effective_start=max(start, since),
                    )
                )
    for provider_id, coverage in provider_flow_coverage.items():
        for account_id in sorted(
            set(coverage)
            - {
                covered_account
                for covered_provider, covered_account in covered_flow_accounts
                if covered_provider == provider_id
            }
        ):
            claim = coverage[account_id]
            coverage_key = (
                "terminal_history_coverage"
                if provider_id in {"matrixport", "quantbase", "schwab"}
                else "finalized_history_coverage"
            )
            admissions.append(
                ProviderFactAdmission(
                    provider_id=provider_id,
                    fact_type="flows",
                    evidence_layer=EvidenceLayer.ACCOUNT_LIVE,
                    disposition=(
                        AdmissionDisposition.AUTHORITATIVE
                        if provider_id in provider_authority
                        else AdmissionDisposition.REFERENCE_ONLY
                    ),
                    effective_start=_day(
                        claim.get("effective_start"),
                        f"{provider_id} flow coverage start",
                    ),
                    effective_end=_day(
                        claim.get("effective_end"),
                        f"{provider_id} flow coverage end",
                    ),
                    account_id=account_id,
                    account_reconciliation_sha256=hashlib.sha256(
                        canonical_json_bytes(
                            {
                                "account_id": account_id,
                                "fact_type": "flows",
                                "provider_id": provider_id,
                                "records": [],
                                coverage_key: dict(claim),
                            }
                        )
                    ).hexdigest(),
                )
            )
    for item in evidence_rows:
        strategy_id = _text(item.get("strategy_id"), "strategy evidence strategy_id")
        if item.get("account") is not None:
            account = _object(item["account"], "strategy evidence account")
            account_provider_id = _text(
                account.get("provider_id") or item.get("provider_id"),
                "strategy evidence account provider_id",
            )
            for scope in _objects(
                account.get("account_scopes"), "strategy evidence account_scopes"
            ):
                admissions.append(
                    ProviderFactAdmission(
                        provider_id=account_provider_id,
                        fact_type="strategy_returns",
                        evidence_layer=EvidenceLayer.ACCOUNT_LIVE,
                        disposition=(
                            AdmissionDisposition.AUTHORITATIVE
                            if strategy_id in strategy_authority
                            else AdmissionDisposition.REFERENCE_ONLY
                        ),
                        effective_start=_day(
                            scope.get("observed_start"), "account observed_start"
                        ),
                        effective_end=_day(
                            scope.get("observed_end"), "account observed_end"
                        ),
                        account_id=_text(scope.get("account_id"), "account_id"),
                        strategy_id=strategy_id,
                        account_reconciliation_sha256=_text(
                            scope.get("reconciliation_sha256"),
                            "account reconciliation sha256",
                        ),
                    )
                )
        if item.get("provider") is not None:
            provider = _object(item["provider"], "strategy evidence provider")
            provider_provider_id = _text(
                provider.get("provider_id") or item.get("provider_id"),
                "strategy evidence provider provider_id",
            )
            admissions.append(
                ProviderFactAdmission(
                    provider_id=provider_provider_id,
                    fact_type="strategy_returns",
                    evidence_layer=EvidenceLayer(
                        provider.get("evidence_layer") or "PROVIDER_LIVE"
                    ),
                    disposition=AdmissionDisposition.RECONCILIATION_ONLY,
                    effective_start=_day(
                        provider.get("observed_start"), "provider observed_start"
                    ),
                    effective_end=_day(
                        provider.get("observed_end"), "provider observed_end"
                    ),
                    strategy_id=strategy_id,
                )
            )
        for block_key, block_layer, block_disposition in (
            ("copy_record", EvidenceLayer.COPY_RECORD, "REFERENCE_ONLY"),
        ):
            if item.get(block_key) is None:
                continue
            block = _object(item[block_key], f"strategy evidence {block_key}")
            admissions.append(
                ProviderFactAdmission(
                    provider_id=_text(
                        block.get("provider_id") or item.get("provider_id"),
                        f"strategy evidence {block_key} provider_id",
                    ),
                    fact_type="strategy_returns",
                    evidence_layer=block_layer,
                    disposition=AdmissionDisposition[block_disposition],
                    effective_start=_day(
                        block.get("observed_start"), f"{block_key} observed_start"
                    ),
                    effective_end=_day(
                        block.get("observed_end"), f"{block_key} observed_end"
                    ),
                    strategy_id=strategy_id,
                )
            )
    return validate_provider_authority(admissions)


def _provider_coverage(
    provider_id: str,
    manifest_coverage: CoverageClaim,
    provider_catalog: Mapping[str, Any],
) -> dict[str, object]:
    """Retain provider-declared limitations without replacing manifest authority."""

    raw_catalog_coverage = provider_catalog.get("coverage")
    if raw_catalog_coverage is None:
        catalog_coverage: Mapping[str, Any] = {}
    else:
        catalog_coverage = _object(
            raw_catalog_coverage, f"{provider_id} catalog coverage"
        )

    def limitations(field: str) -> list[str]:
        raw = catalog_coverage.get(field, [])
        if not isinstance(raw, list):
            raise ProviderLedgerError(
                f"{provider_id} catalog coverage.{field} must be a list"
            )
        return sorted(
            {_text(item, f"{provider_id} catalog coverage.{field}") for item in raw}
        )

    catalog_known_gaps = limitations("known_gaps")
    out_of_boundary = limitations("out_of_boundary")
    authoritative = manifest_coverage.to_dict()
    authoritative["known_gaps"] = sorted(
        {
            *(
                _text(item, f"{provider_id} manifest coverage.known_gaps")
                for item in manifest_coverage.known_gaps
            ),
            *catalog_known_gaps,
        }
    )
    authoritative["out_of_boundary"] = out_of_boundary
    structural_boundaries = limitations("structural_boundaries")
    if (
        structural_boundaries
    ):  # absent otherwise: other providers' ledger ids do not move
        authoritative["structural_boundaries"] = structural_boundaries
    return authoritative


def _source_segment(
    authority: Mapping[str, Any],
    provider_id: str,
    identity: ProviderGenerationIdentity,
    manifest: GenerationManifest,
) -> dict[str, Any]:
    source_id = _PROVIDER_SOURCE_SEGMENTS[provider_id]
    source = _object(
        _object(authority["sources"], "financial MVP sources")[source_id],
        f"source segment {source_id}",
    )
    if authority.get("run_observation") is None:
        generation = _object(
            source.get("current_generation"), f"{source_id}.generation"
        )
        if generation != {
            "as_of": manifest.as_of_date.isoformat(),
            "generation_id": identity.generation_id,
            "sha256": identity.manifest_sha256,
        }:
            raise ProviderLedgerError(
                f"{provider_id} generation differs from financial MVP authority"
            )
    else:
        _observed_provider_selection(
            _object(authority["run_observation"], "run observation"),
            provider_id,
            identity.to_dict()
            | {
                "root": _object(
                    _object(authority["run_observation"], "run observation")[
                        "providers"
                    ],
                    "run observation providers",
                )[provider_id]["root"]
            },
            _day(
                _object(authority["run_observation"], "run observation")[
                    "financial_cutoff"
                ],
                "run observation cutoff",
            ),
        )
    admission = _object(source.get("admission"), f"{source_id}.admission")
    if not str(admission.get("transform") or "").startswith("provider-ledger"):
        raise ProviderLedgerError(
            f"{provider_id} source is not authorized for provider-ledger admission"
        )
    if source.get("capture_status") != "CAPTURED_GOVERNED":
        raise ProviderLedgerError(f"{provider_id} source is not governed capture")
    admitted_facts = set(_strings(admission.get("facts"), f"{source_id}.facts"))
    required_facts = {
        _DATA_CLASS_ADMISSION_FACT[data_class]
        for data_class in _strings(
            source.get("data_classes"), f"{source_id}.data_classes"
        )
        if data_class in _DATA_CLASS_ADMISSION_FACT
    }
    if not required_facts.issubset(admitted_facts):
        raise ProviderLedgerError(
            f"{provider_id} product data classes differ from admission facts"
        )
    return source


def _validate_current_census_provider_generations(
    authority: Mapping[str, Any],
    identities: Sequence[ProviderGenerationIdentity],
    manifests: Mapping[str, GenerationManifest],
) -> None:
    """Bind candidate inputs to the contract's direct provider-lane census.

    The accepted provider-ledger generation is retained history evidence.  It
    is not the authority for a new candidate's provider inputs; those inputs
    must match the frozen direct lanes in ``current_census`` independently.
    """

    contract = _object(authority.get("contract"), "financial MVP contract")
    census = _object(contract.get("current_census"), "current_census")
    lanes = _objects(census.get("provider_lanes"), "current_census.provider_lanes")
    expected: dict[str, dict[str, Any]] = {}
    for lane in lanes:
        provider_id = _text(
            lane.get("provider_id"), "current census provider_id"
        ).lower()
        generation = lane.get("generation")
        if generation is None:
            continue
        if provider_id in expected:
            raise ProviderLedgerError(
                f"current census provider generation is duplicated: {provider_id}"
            )
        expected[provider_id] = _object(
            generation, f"current census provider generation {provider_id}"
        )

    selected = {identity.provider_id: identity for identity in identities}
    if (
        set(expected) != set(_PROVIDER_CATALOGS)
        or len(selected) != len(identities)
        or set(selected) != set(expected)
        or set(manifests) != set(expected)
    ):
        raise ProviderLedgerError("current census provider generation set differs")

    for provider_id, generation in expected.items():
        identity = selected[provider_id]
        manifest = manifests[provider_id]
        if authority.get("run_observation") is not None:
            observation = _object(authority["run_observation"], "run observation")
            _observed_provider_selection(
                observation,
                provider_id,
                identity.to_dict()
                | {
                    "root": _object(
                        _object(observation["providers"], "run observation providers")[
                            provider_id
                        ],
                        f"{provider_id} observation",
                    )["root"]
                },
                _day(observation["financial_cutoff"], "run observation cutoff"),
            )
            continue
        if (
            identity.generation_id != generation.get("generation_id")
            or identity.manifest_sha256 != generation.get("manifest_sha256")
            or manifest.as_of_date.isoformat() != generation.get("as_of")
        ):
            raise ProviderLedgerError(
                f"{provider_id} generation differs from current census authority"
            )


def _catalog_dataset_items(
    provider_id: str, catalog: Mapping[str, Any], schema_version: str
) -> list[ProviderDatasetInventoryItem]:
    items: list[ProviderDatasetInventoryItem] = []

    def visit(value: Mapping[str, Any], prefix: str = "") -> None:
        for key in sorted(value):
            child = value[key]
            path = f"{prefix}/{key}" if prefix else str(key)
            if isinstance(child, list):
                content = _canonical_json_value_bytes(child)
                items.append(
                    ProviderDatasetInventoryItem(
                        provider_id=provider_id,
                        item_kind=DatasetItemKind.CATALOG_DATASET,
                        item_id=path,
                        sha256=hashlib.sha256(content).hexdigest(),
                        size_bytes=len(content),
                        schema_name=f"{provider_id}-catalog-dataset",
                        schema_version=schema_version,
                        record_count=len(child),
                    )
                )
            elif isinstance(child, dict):
                visit(child, path)

    visit(catalog)
    return items


def _provider_inventory(
    provider_id: str,
    manifest: GenerationManifest,
    catalog: Mapping[str, Any],
    source: Mapping[str, Any],
) -> list[ProviderDatasetInventoryItem]:
    items = [
        ProviderDatasetInventoryItem(
            provider_id=provider_id,
            item_kind=DatasetItemKind.ARTIFACT,
            item_id=artifact.artifact_id,
            sha256=artifact.sha256,
            size_bytes=artifact.size_bytes,
            schema_name=artifact.schema_name,
            schema_version=artifact.schema_version,
        )
        for artifact in manifest.artifacts
    ]
    items.extend(
        ProviderDatasetInventoryItem(
            provider_id=provider_id,
            item_kind=DatasetItemKind.COVERAGE_FACT_TYPE,
            item_id=fact_type,
            sha256=hashlib.sha256(
                canonical_json_bytes(
                    {"fact_type": fact_type, "provider_id": provider_id}
                )
            ).hexdigest(),
            size_bytes=len(fact_type.encode("utf-8")),
            schema_name="generation-coverage-fact-type",
            schema_version="1",
            record_count=None,
        )
        for fact_type in sorted(manifest.coverage.fact_types)
    )
    items.extend(
        _catalog_dataset_items(
            provider_id, catalog, str(catalog.get("catalog_schema_version"))
        )
    )
    # The product data-class item is an input to the policy's admitted-binding
    # digest, so its identity must exclude that policy to avoid a digest cycle.
    source_identity = dict(source)
    source_admission = dict(_object(source.get("admission"), "source admission"))
    source_admission.pop("dataset_disposition_policy", None)
    source_identity["admission"] = source_admission
    source_sha256 = hashlib.sha256(canonical_json_bytes(source_identity)).hexdigest()
    items.extend(
        ProviderDatasetInventoryItem(
            provider_id=provider_id,
            item_kind=DatasetItemKind.PRODUCT_DATA_CLASS,
            item_id=str(data_class),
            sha256=hashlib.sha256(
                canonical_json_bytes(
                    {
                        "data_class": data_class,
                        "source_segment_id": source["source_id"],
                        "source_segment_sha256": source_sha256,
                    }
                )
            ).hexdigest(),
            size_bytes=len(str(data_class).encode("utf-8")),
            schema_name="financial-mvp-source-data-class",
            schema_version="1",
            record_count=None,
        )
        for data_class in sorted(
            _text(item, f"{source['source_id']}.data_class")
            for item in source.get("data_classes", [])
        )
    )
    return items


def _dataset_disposition_policy(source: Mapping[str, Any]) -> dict[str, Any]:
    admission = _object(source.get("admission"), "source admission")
    policy = _object(
        admission.get("dataset_disposition_policy"),
        "source admission dataset disposition policy",
    )
    if policy.get("policy_id") != "PROVIDER_ADMIT_OR_DECLARE_V1":
        raise ProviderLedgerError("provider dataset disposition policy differs")
    if policy.get("policy_version") != "1":
        raise ProviderLedgerError("provider dataset disposition policy version differs")
    if policy.get("policy_owner") != "PRODUCT_OWNER_GOVERNING_ISSUE_303":
        raise ProviderLedgerError("provider dataset disposition policy owner differs")
    if policy.get("authority_issue") != 303:
        raise ProviderLedgerError("provider dataset disposition authority differs")
    _run_id(
        policy.get("upstream_inventory_sha256"),
        "provider upstream inventory digest",
    )
    _run_id(
        policy.get("admitted_item_set_sha256"),
        "provider admitted item set digest",
    )
    _run_id(
        policy.get("product_data_class_set_sha256"),
        "provider product data-class set digest",
    )
    if (
        not isinstance(policy.get("admitted_item_count"), int)
        or policy["admitted_item_count"] < 0
    ):
        raise ProviderLedgerError("provider admitted item count is invalid")
    if (
        not isinstance(policy.get("product_data_class_count"), int)
        or policy["product_data_class_count"] < 1
    ):
        raise ProviderLedgerError("provider product data-class count is invalid")
    _strings(
        policy.get("allowed_exclusion_reasons"),
        "provider allowed exclusion reasons",
    )
    _day(policy.get("effective_start"), "provider disposition effective_start")
    if policy.get("effective_end") is not None:
        _day(policy["effective_end"], "provider disposition effective_end")
    return policy


def _inventory_digest(items: Sequence[ProviderDatasetInventoryItem]) -> str:
    return provider_upstream_inventory_digest(items)


def _admitted_item_set_digest(
    dispositions: Sequence[ProviderDatasetDisposition],
) -> tuple[int, str]:
    return admitted_binding_set_digest(dispositions)


def _product_data_class_set_digest(
    inventory: Sequence[ProviderDatasetInventoryItem],
) -> tuple[int, str]:
    return product_data_class_set_digest(inventory)


def _exclusion_readiness_impact(
    policy: Mapping[str, Any], source: Mapping[str, Any], reason: str
) -> str:
    """Resolve the readiness impact the owner policy assigns to one exclusion.

    A REQUIRED data class that materialized nothing blocks the product.  A
    source item inside a provider bundle that no product fact references does
    not: it is still recorded and published as an exclusion, but it has no
    current product effect.  The policy may map each allowed reason to its own
    impact; with no map the single scalar that predates it still governs, so
    an unamended contract behaves exactly as before.
    """

    by_reason = policy.get("exclusion_readiness_impact_by_reason")
    if isinstance(by_reason, Mapping) and reason in by_reason:
        return _text(by_reason[reason], "exclusion readiness impact by reason")
    default = policy.get("exclusion_readiness_impact")
    if default is not None:
        return _text(default, "exclusion readiness impact")
    return (
        "REQUIRED_NOT_READY"
        if source.get("product_requirement") == "REQUIRED"
        else "NO_CURRENT_PRODUCT_EFFECT"
    )


def _materialized_rows(
    provider_id: str,
    item: ProviderDatasetInventoryItem,
    provider_facts: Mapping[str, Sequence[Mapping[str, Any]]],
    provider_strategy_returns: Sequence[Mapping[str, Any]],
) -> tuple[tuple[str, ...], list[dict[str, Any]]]:
    target_facts: tuple[str, ...] = ()
    rows: Sequence[Mapping[str, Any]] = ()
    if item.item_kind is DatasetItemKind.PRODUCT_DATA_CLASS:
        target = _DATA_CLASS_TARGET_FACT.get(item.item_id)
        if target == "provider_strategy_returns":
            rows = [
                row
                for row in provider_strategy_returns
                if row.get("provider_id") == provider_id
            ]
        elif target is not None:
            rows = provider_facts.get(target, ())
        if target is not None:
            target_facts = (target,)
    elif item.item_kind is DatasetItemKind.CATALOG_DATASET:
        if "/" not in item.item_id:
            target = _SOURCE_FACT_TARGET.get(item.item_id)
            if target is not None and (
                target not in _NATIVE_LEVERAGE_OBSERVATION_FACTS
                or target in provider_facts
            ):
                target_facts = (target,)
                rows = provider_facts.get(target, ())
    elif item.item_kind is DatasetItemKind.COVERAGE_FACT_TYPE:
        target = _SOURCE_FACT_TARGET.get(item.item_id)
        if target is not None and (
            target not in _NATIVE_LEVERAGE_OBSERVATION_FACTS or target in provider_facts
        ):
            target_facts = (target,)
            rows = provider_facts.get(target, ())
    elif item.item_kind is DatasetItemKind.ARTIFACT:
        if (
            provider_id == "portfolio123"
            and item.item_id == "tables/har_managed_performance.parquet"
        ):
            target_facts = ("provider_strategy_returns",)
            rows = [
                row
                for row in provider_strategy_returns
                if row.get("provider_id") == provider_id
            ]
        else:
            matched: dict[str, list[Mapping[str, Any]]] = {}
            for fact_name, fact_rows in provider_facts.items():
                selected = [
                    row
                    for row in fact_rows
                    if row.get("source_artifact_id") == item.item_id
                ]
                if selected:
                    matched[fact_name] = selected
            target_facts = tuple(sorted(matched))
            rows = [row for fact_name in target_facts for row in matched[fact_name]]
    return target_facts, [dict(row) for row in rows]


def _row_bounds(rows: Sequence[Mapping[str, Any]]) -> tuple[date, date]:
    observed = []
    for row in rows:
        if row.get("measurement_basis") is not None:
            source_days = [
                _day(row[field], f"materialized row {field}")
                for field in _NATIVE_LEVERAGE_DATE_FIELDS
                if row.get(field) not in {None, ""}
            ]
            if not source_days:
                raise ProviderLedgerError(
                    "admitted dataset lacks an exact observed interval"
                )
            observed.extend(source_days)
            continue
        raw = row.get("date")
        observed_day = (
            _day(raw, "materialized row date")
            if raw not in {None, ""}
            else _row_day(row)
        )
        if observed_day is None:
            raise ProviderLedgerError(
                "admitted dataset lacks an exact observed interval"
            )
        observed.append(observed_day)
    if not observed:
        raise ProviderLedgerError("admitted dataset lacks an exact observed interval")
    return min(observed), max(observed)


def _dataset_disposition(
    item: ProviderDatasetInventoryItem,
    source: Mapping[str, Any],
    policy: Mapping[str, Any],
    source_observed_start: date,
    source_observed_end: date,
    provider_facts: Mapping[str, Sequence[Mapping[str, Any]]],
    provider_strategy_returns: Sequence[Mapping[str, Any]],
    contract_digest: str,
) -> ProviderDatasetDisposition:
    target_facts, rows = _materialized_rows(
        item.provider_id, item, provider_facts, provider_strategy_returns
    )
    source_sha256 = hashlib.sha256(canonical_json_bytes(source)).hexdigest()
    consumers = tuple(sorted(_strings(source.get("consumers"), "source consumers")))
    invalidated = tuple(
        sorted(_strings(source.get("invalidated_outputs"), "invalidated outputs"))
    ) or ("NO_CURRENT_PRODUCT_OUTPUT",)
    units = _object(source.get("units"), "source units")
    temporal = _object(source.get("temporal"), "source temporal")
    admission = _object(source.get("admission"), "source admission")
    evidence_layer = _text(source.get("evidence_layer"), "source evidence_layer")
    actual_layers = {
        str(row.get("evidence_layer"))
        for row in rows
        if row.get("evidence_layer") not in {None, ""}
    }
    reason: str | None = None
    if not consumers:
        reason = "NO_CURRENT_PRODUCT_CONSUMER"
    elif not rows or not target_facts:
        reason = (
            "REQUIRED_DATA_CLASS_NOT_MATERIALIZED"
            if item.item_kind is DatasetItemKind.PRODUCT_DATA_CLASS
            else "SOURCE_ITEM_NOT_ADMITTED_TO_CURRENT_LEDGER"
        )
    elif actual_layers and not actual_layers <= (
        _SOURCE_LAYER_FAMILY.get(evidence_layer, {evidence_layer})
        if str(admission.get("transform") or "").startswith("P123_")
        else {evidence_layer}
    ):
        reason = "MATERIALIZED_EVIDENCE_LAYER_DIFFERS_FROM_PRODUCT_AUTHORITY"
    required_admission_facts = {
        _TARGET_ADMISSION_FACT[target_fact]
        for target_fact in target_facts
        if target_fact in _TARGET_ADMISSION_FACT
    }
    if len(required_admission_facts) != len(target_facts):
        raise ProviderLedgerError(
            f"{item.provider_id} materialized target fact is not governed"
        )
    admitted_facts = set(_strings(admission.get("facts"), "source admission facts"))
    if not required_admission_facts.issubset(admitted_facts):
        raise ProviderLedgerError(
            f"{item.provider_id} materialized target facts differ from authority"
        )
    authority_ref = (
        f"contract:{contract_digest}#source_segments/{source['source_id']};"
        f"issue:{policy['authority_issue']}"
    )
    policy_effective_start = _day(
        policy["effective_start"], "provider disposition effective_start"
    )
    policy_effective_end = (
        None
        if policy.get("effective_end") is None
        else _day(policy["effective_end"], "provider disposition effective_end")
    )
    policy_id = _text(policy["policy_id"], "provider disposition policy_id")
    policy_version = _text(
        policy["policy_version"], "provider disposition policy_version"
    )
    policy_owner = _text(policy["policy_owner"], "provider disposition policy_owner")
    if reason is not None:
        return ProviderDatasetDisposition(
            provider_id=item.provider_id,
            item_kind=item.item_kind,
            item_id=item.item_id,
            item_sha256=item.sha256,
            action=DatasetDispositionAction.EXCLUDE,
            source_segment_id=str(source["source_id"]),
            source_segment_sha256=source_sha256,
            authority_ref=authority_ref,
            readiness_impact=_exclusion_readiness_impact(policy, source, reason),
            consumers=consumers,
            invalidated_outputs=invalidated,
            evidence_layer=evidence_layer,
            units=_text(units.get("measurement"), "source measurement"),
            currency=_text(units.get("currency"), "source currency"),
            timezone=_text(temporal.get("timezone"), "source timezone"),
            calendar=_text(temporal.get("calendar"), "source calendar"),
            materialized_record_count=0,
            policy_id=policy_id,
            policy_version=policy_version,
            policy_owner=policy_owner,
            policy_effective_start=policy_effective_start,
            policy_effective_end=policy_effective_end,
            source_observed_start=source_observed_start,
            source_observed_end=source_observed_end,
            data_class=(
                item.item_id
                if item.item_kind is DatasetItemKind.PRODUCT_DATA_CLASS
                else None
            ),
            reason=reason,
        )
    start, end = _row_bounds(rows)
    materialized = _canonical_json_value_bytes(
        {"rows": rows, "target_facts": list(target_facts)}
    )
    return ProviderDatasetDisposition(
        provider_id=item.provider_id,
        item_kind=item.item_kind,
        item_id=item.item_id,
        item_sha256=item.sha256,
        action=DatasetDispositionAction.ADMIT,
        source_segment_id=str(source["source_id"]),
        source_segment_sha256=source_sha256,
        authority_ref=authority_ref,
        readiness_impact="ADMITTED",
        consumers=consumers,
        invalidated_outputs=(),
        evidence_layer=evidence_layer,
        units=_text(units.get("measurement"), "source measurement"),
        currency=_text(units.get("currency"), "source currency"),
        timezone=_text(temporal.get("timezone"), "source timezone"),
        calendar=_text(temporal.get("calendar"), "source calendar"),
        materialized_record_count=len(rows),
        policy_id=policy_id,
        policy_version=policy_version,
        policy_owner=policy_owner,
        policy_effective_start=policy_effective_start,
        policy_effective_end=policy_effective_end,
        source_observed_start=source_observed_start,
        source_observed_end=source_observed_end,
        materialized_sha256=hashlib.sha256(materialized).hexdigest(),
        observed_start=start,
        observed_end=end,
        data_class=(
            item.item_id
            if item.item_kind is DatasetItemKind.PRODUCT_DATA_CLASS
            else None
        ),
        target_facts=target_facts,
        transform=_text(admission.get("transform"), "source admission transform"),
        transform_version=_text(admission.get("version"), "source admission version"),
    )


def _catalog_row_key(item: Mapping[str, Any]) -> tuple[str, str, str]:
    """The order of every fact list in the catalog (and of the rows an admission hashes)."""

    return (
        str(item["provider_id"]),
        str(item.get("as_of_date") or item.get("event_date") or ""),
        str(item["record_id"]),
    )


def _admit_or_declare_receipt(
    authority: Mapping[str, Any],
    identities: Sequence[ProviderGenerationIdentity],
    manifests: Mapping[str, GenerationManifest],
    catalogs: Mapping[str, Mapping[str, Any]],
    provider_facts: Mapping[str, Mapping[str, Sequence[Mapping[str, Any]]]],
    provider_strategy_returns: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, Any], bytes]:
    inventory: list[ProviderDatasetInventoryItem] = []
    dispositions: list[ProviderDatasetDisposition] = []
    providers = []
    observed_receipt_providers: list[dict[str, Any]] = []
    run_observation = authority.get("run_observation")
    by_provider = {item.provider_id: item for item in identities}
    for provider_id in sorted(_PROVIDER_CATALOGS):
        identity = by_provider[provider_id]
        manifest = manifests[provider_id]
        source = _source_segment(authority, provider_id, identity, manifest)
        policy = _dataset_disposition_policy(source)
        provider_items = _provider_inventory(
            provider_id, manifest, catalogs[provider_id], source
        )
        observed_inventory_digest = _inventory_digest(provider_items)
        if (
            run_observation is None
            and observed_inventory_digest != policy["upstream_inventory_sha256"]
        ):
            raise ProviderLedgerError(
                f"{provider_id} upstream dataset inventory differs from authority"
            )
        product_class_count, product_class_digest = _product_data_class_set_digest(
            provider_items
        )
        if (
            product_class_count != policy["product_data_class_count"]
            or product_class_digest != policy["product_data_class_set_sha256"]
        ):
            raise ProviderLedgerError(
                f"{provider_id} product data-class set differs from authority"
            )
        policy_start = _day(
            policy["effective_start"], "provider disposition effective_start"
        )
        policy_end = (
            None
            if policy.get("effective_end") is None
            else _day(policy["effective_end"], "provider disposition effective_end")
        )
        policy_day = (
            _day(
                _object(run_observation, "run observation")["financial_cutoff"],
                "run observation cutoff",
            )
            if run_observation is not None
            else manifest.as_of_date
        )
        if policy_start > policy_day or (
            policy_end is not None and policy_end < policy_day
        ):
            raise ProviderLedgerError(
                f"{provider_id} dataset disposition policy does not cover generation"
            )
        if (
            manifest.coverage.observed_start is None
            or manifest.coverage.observed_end is None
        ):
            raise ProviderLedgerError(
                f"{provider_id} manifest lacks dataset disposition interval"
            )
        # Source coverage is a capture-envelope fact.  The producer has already
        # applied the run observation cutoff to the materialized facts, whose
        # observed_* bounds are carried separately by each disposition.  Never
        # rewrite a later capture envelope into a reversed source interval.
        source_observed_end = manifest.coverage.observed_end
        inventory.extend(provider_items)
        provider_dispositions = [
            _dataset_disposition(
                item,
                source,
                policy,
                manifest.coverage.observed_start,
                source_observed_end,
                provider_facts[provider_id],
                provider_strategy_returns,
                str(authority["contract_semantic_sha256"]),
            )
            for item in provider_items
        ]
        admitted_count, admitted_digest = _admitted_item_set_digest(
            provider_dispositions
        )
        if run_observation is None and (
            admitted_count != policy["admitted_item_count"]
            or admitted_digest != policy["admitted_item_set_sha256"]
        ):
            raise ProviderLedgerError(
                f"{provider_id} admitted dataset set differs from authority"
            )
        allowed_reasons = set(
            _strings(
                policy["allowed_exclusion_reasons"],
                "provider allowed exclusion reasons",
            )
        )
        for disposition in provider_dispositions:
            if disposition.action is DatasetDispositionAction.EXCLUDE:
                if disposition.reason not in allowed_reasons:
                    raise ProviderLedgerError(
                        f"{provider_id} dataset exclusion is not authorized"
                    )
                if disposition.readiness_impact != _exclusion_readiness_impact(
                    policy, source, disposition.reason or ""
                ):
                    raise ProviderLedgerError(
                        f"{provider_id} dataset exclusion readiness differs"
                    )
        dispositions.extend(provider_dispositions)
        if run_observation is not None:
            selection = _object(
                _object(run_observation, "run observation")["providers"],
                "run observation providers",
            )[provider_id]
            observed_receipt_providers.append(
                {
                    "catalog_sha256": identity.catalog_sha256,
                    "finality_evidence": _path_free_ref(selection["finality_evidence"]),
                    "finality_interpretation": _validate_observed_finality_evidence(
                        provider_id, selection
                    ),
                    "finalized_through": selection["finalized_through"],
                    "generation_as_of_date": manifest.as_of_date.isoformat(),
                    "generation_id": identity.generation_id,
                    "historical_admitted_item_count": policy["admitted_item_count"],
                    "historical_admitted_item_set_sha256": policy[
                        "admitted_item_set_sha256"
                    ],
                    "historical_inventory_sha256": policy["upstream_inventory_sha256"],
                    "manifest_sha256": identity.manifest_sha256,
                    "observed_admitted_item_count": admitted_count,
                    "observed_admitted_item_set_sha256": admitted_digest,
                    "observed_inventory_count": len(provider_items),
                    "observed_inventory_sha256": observed_inventory_digest,
                    "provider_id": provider_id,
                    "qualification": identity.qualification.value,
                }
            )
        providers.append(
            {
                **identity.to_dict(),
                "adapter_name": manifest.adapter.name,
                "adapter_version": manifest.adapter.version,
                "coverage_boundary": manifest.coverage.boundary,
                "coverage_status": manifest.coverage.status.value,
                "generation_as_of_date": manifest.as_of_date.isoformat(),
                "observed_end": manifest.coverage.observed_end.isoformat(),
                "observed_start": manifest.coverage.observed_start.isoformat(),
                "source_segment_id": source["source_id"],
                "source_segment_sha256": hashlib.sha256(
                    canonical_json_bytes(source)
                ).hexdigest(),
            }
        )
    ordered_inventory, ordered_dispositions = validate_dataset_dispositions(
        inventory, dispositions
    )
    inventory_rows = [item.to_dict() for item in ordered_inventory]
    disposition_rows = [item.to_dict() for item in ordered_dispositions]
    blocked = [
        item
        for item in ordered_dispositions
        if item.action is DatasetDispositionAction.EXCLUDE
        and item.readiness_impact == "REQUIRED_NOT_READY"
    ]
    receipt = {
        "admission_gate_status": "PASS",
        "census_id": authority["census_id"],
        "census_sha256": authority["census_sha256"],
        "contract_raw_sha256": authority["contract_raw_sha256"],
        "contract_semantic_sha256": authority["contract_semantic_sha256"],
        "disposition_sha256": hashlib.sha256(
            _canonical_json_value_bytes(disposition_rows)
        ).hexdigest(),
        "dispositions": disposition_rows,
        "invalidated_outputs": sorted(
            {output for item in blocked for output in item.invalidated_outputs}
        ),
        "inventory": inventory_rows,
        "inventory_sha256": hashlib.sha256(
            _canonical_json_value_bytes(inventory_rows)
        ).hexdigest(),
        "product_id": authority["product_id"],
        "product_readiness": (
            "REQUIRED_NOT_READY" if blocked else "READY_FOR_COMPOSITION"
        ),
        "product_version": authority["product_version"],
        "provider_generations": providers,
        "receipt_type": "PROVIDER_ADMIT_OR_DECLARE_V1",
        "schema_version": ADMIT_OR_DECLARE_SCHEMA_VERSION,
    }
    if run_observation is not None:
        observation = _object(run_observation, "run observation")
        receipt["run_observation"] = {
            "captured_at_utc": observation["captured_at_utc"],
            "financial_cutoff": observation["financial_cutoff"],
            "path": Path(str(authority["run_observation_path"])).name,
            "policy_contract_sha256": authority["contract_raw_sha256"],
            "providers": observed_receipt_providers,
            "sha256": authority["run_observation_sha256"],
            "size_bytes": authority["run_observation_size_bytes"],
        }
    validate_admit_or_declare_receipt(
        receipt,
        product_authority=authority,
        source_segments=_object(authority["sources"], "financial MVP sources"),
        provider_generations={str(row["provider_id"]): row for row in providers},
    )
    return receipt, canonical_json_bytes(receipt)


def _generation_as_of_date(
    financial_cutoff: date, artifacts: Sequence[SourceArtifact]
) -> date:
    """Return source-generation provenance, separate from financial cutoff.

    The cutoff is the owner-selected financial boundary.  A selected source
    generation may have a later as-of date; that generation date is provenance,
    not necessarily a native capture timestamp and not a request to advance
    the financial projection or the execution clock.
    """

    return max(financial_cutoff, *(artifact.as_of_date for artifact in artifacts))


def _own_account_items(
    provider_id: str,
    catalog: Mapping[str, Any],
    items: Sequence[Any],
    key: str | None,
) -> list[Any]:
    """Catalog-level account facts (closure dates, empty position sets) of one provider.

    Each item must name an account of the same provider catalog: a provider cannot assert a
    closure or an empty position set for another provider's account.
    """

    own = {
        str(account["account_id"])
        for account in _objects(catalog.get("accounts", []), f"{provider_id}.accounts")
    }
    for item in items:
        account_id = str(item[key] if key is not None else item)
        if account_id not in own:
            raise ProviderLedgerError(
                f"{provider_id} catalog names an account outside its own accounts: {account_id}"
            )
    return list(items)


@_catalog_decimal_context
def build_catalog(
    spec_path: Path,
) -> tuple[dict[str, Any], GenerationManifest, bytes, bytes]:
    """Build one deterministic provider-ledger catalog and manifest."""

    spec = _load_spec(spec_path)
    authority = _financial_mvp_authority(spec)
    as_of = _day(spec["as_of_date"], "spec.as_of_date")
    run_observation = authority.get("run_observation")
    fx_rates = (
        _portfolio_fx_rates(
            spec["portfolio_fx_rates"],
            as_of,
            _object(authority.get("contract"), "financial MVP contract"),
        )
        if "portfolio_fx_rates" in spec
        else None
    )
    reserve_nav_windows = (
        _reserve_nav_windows(spec["account_roles"]) if "account_roles" in spec else None
    )
    fill_closes = (
        _quantbase_fill_closes(spec["quantbase_fill_closes"])
        if "quantbase_fill_closes" in spec
        else None
    )
    # Governed official closes that only test a position's share count; unlike
    # ``quantbase_fill_closes`` they never restate a NAV day.
    position_closes = (
        _quantbase_fill_closes(
            spec["quantbase_position_closes"], "quantbase_position_closes"
        )
        if "quantbase_position_closes" in spec
        else None
    )
    rollback = (
        _quantbase_rollback(spec["quantbase_rollback"])
        if "quantbase_rollback" in spec
        else None
    )
    retired_capture = (
        _quantbase_retired_capture(spec["quantbase_retired_capture"])
        if "quantbase_retired_capture" in spec
        else None
    )
    provenance, provenance_artifact = _provenance(spec)
    accounts, strategies, assignments = _assignment_index(
        provenance, _object(authority.get("contract"), "financial MVP contract")
    )
    identities: list[ProviderGenerationIdentity] = []
    provider_coverage: list[dict[str, Any]] = []
    provider_artifacts: list[SourceArtifact] = []
    if fx_rates is not None:
        provider_artifacts.extend(fx_rates[2])
    combined: dict[str, list[dict[str, Any]]] = defaultdict(list)
    exceptions: list[dict[str, Any]] = []
    catalogs: dict[str, dict[str, Any]] = {}
    manifests: dict[str, GenerationManifest] = {}
    provider_roots: dict[str, Path] = {}
    provider_facts: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for provider_id in sorted(_PROVIDER_CATALOGS):
        provider_ref = _object(spec["providers"], "providers")[provider_id]
        identity, manifest, provider_catalog, artifacts, root = _provider(
            provider_id,
            provider_ref,
            as_of,
            run_observation=(
                _object(run_observation, "run observation")
                if run_observation is not None
                else None
            ),
        )
        identities.append(identity)
        catalogs[provider_id] = provider_catalog
        manifests[provider_id] = manifest
        provider_roots[provider_id] = root
        provider_artifacts.extend(artifacts)
        provider_coverage.append(
            {
                "coverage": _provider_coverage(
                    provider_id, manifest.coverage, provider_catalog
                ),
                "generation_as_of_date": manifest.as_of_date.isoformat(),
                "generation_id": manifest.generation_id,
                "provider_id": provider_id,
                "qualification": identity.qualification.value,
            }
        )
        facts, findings = _project_account_facts(
            provider_id,
            identity.generation_id,
            provider_catalog,
            accounts,
            strategies,
            assignments,
            manifest=manifest,
            root=root,
            fx_rates=fx_rates if provider_id == "matrixport" else None,
            fill_closes=fill_closes,
            position_closes=position_closes,
            rollback=rollback,
            requested_as_of=as_of if run_observation is not None else None,
            financial_cutoff=(
                min(
                    as_of,
                    _day(
                        _object(
                            _object(run_observation, "run observation")["providers"],
                            "run observation providers",
                        )[provider_id]["finalized_through"],
                        f"{provider_id} observation finality",
                    ),
                )
                if run_observation is not None
                else as_of
            ),
        )
        provider_facts[provider_id] = facts
        for fact_type, rows in facts.items():
            combined[fact_type].extend(rows)
        exceptions.extend(findings)
    zero_sets: list[tuple[str, list[dict[str, Any]], list[SourceArtifact]]] = []
    zero_projected: list[dict[str, Any]] = []
    # Ledger-derived (statement/closure) rows that join `combined` after the provider facts.  The
    # baseline stage re-derives the admission receipt from the FINAL catalog rows of each provider,
    # so the ledger's receipt must count the same rows: they are added to the receipt's facts
    # below, keyed (provider, fact).  Specs without these keys add nothing (receipts unchanged).
    receipt_extra: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if "zero_financing_observations" in spec:
        # the account type rule reaches back to each account's first NAV day
        first_nav: dict[str, date] = {}
        for facts_ in provider_facts.values():
            for nav_row in facts_.get("nav_observations", []):
                day_ = _day(nav_row["as_of_date"], "nav as_of_date")
                account_ = str(nav_row["account_id"])
                if account_ not in first_nav or day_ < first_nav[account_]:
                    first_nav[account_] = day_
        pin = spec["zero_financing_observations"]
        zero_financing = _zero_financing_rows(
            {k: v for k, v in pin.items() if k != "replays"},
            accounts,
            set(spec["providers"]),
            as_of,
            first_nav,
        )
        zero_sets.append(zero_financing)
        for replay_ref in _objects(pin.get("replays", []), "zero_financing replays"):
            zero_sets.append(
                _zero_financing_replay_rows(
                    replay_ref,
                    set(spec["providers"]),
                    provider_facts,
                    as_of,
                    first_nav,
                )
            )
    for zero_provider, zero_rows, zero_artifacts in zero_sets:
        # each row must belong to an account this provider's own generation observes, and
        # rows past the provider's financial cutoff are not projected
        observed_accounts = {
            row["account_id"]
            for row in provider_facts.get(zero_provider, {}).get("nav_observations", [])
        }
        if any(row["account_id"] not in observed_accounts for row in zero_rows):
            raise ProviderLedgerError(
                "zero_financing_observations name an account the provider does not observe"
            )
        zero_cutoff = (
            min(
                as_of,
                _day(
                    _object(
                        _object(run_observation, "run observation")["providers"],
                        "run observation providers",
                    )[zero_provider]["finalized_through"],
                    f"{zero_provider} observation finality",
                ),
            )
            if run_observation is not None
            else as_of
        )
        # a provider fact is admitted downstream only under the provider's selected
        # generation; the statement-derived generation id stays beside it
        projected = [
            {
                **row,
                "generation_id": manifests[zero_provider].generation_id,
                "observation_generation_id": row["generation_id"],
            }
            for row in zero_rows
            if date.fromisoformat(row["as_of_date"]) <= zero_cutoff
        ]
        zero_projected.extend(projected)
        if projected:  # never create an empty fact collection (ids must not move)
            combined["financing_liability_observations"].extend(projected)
            exceptions.extend(
                {
                    "account_in_provenance": row["account_id"] in accounts,
                    "effective_date": row["as_of_date"],
                    "fact_type": "financing_liability_observations",
                    "mapping_reason": row["mapping_reason"],
                    "provider_id": zero_provider,
                    "record_id": row["record_id"],
                    "status": "UNMAPPED",
                }
                for row in projected
            )
        provider_artifacts.extend(zero_artifacts)
    if "schwab_gross_exposure" in spec:
        exposure_rows, exposure_artifacts = _schwab_gross_exposure_rows(
            spec["schwab_gross_exposure"],
            set(spec["providers"]),
            as_of,
            combined,
            zero_projected,
            manifests,
            [
                str(item)
                for item in catalogs.get(
                    spec["schwab_gross_exposure"]["provider_id"], {}
                ).get("empty_position_account_ids", [])
            ],
        )
        combined["leverage_exposure_observations"].extend(exposure_rows)
        for row in exposure_rows:
            receipt_extra.setdefault(
                (str(row["provider_id"]), "leverage_exposure_observations"), []
            ).append(row)
        provider_artifacts.extend(exposure_artifacts)
    if "schwab_margin_interest" in spec:
        interest_rows, interest_artifacts = _schwab_margin_interest_rows(
            spec["schwab_margin_interest"],
            set(spec["providers"]),
            as_of,
            combined,
            manifests,
        )
        combined["financing_cost_observations"].extend(interest_rows)
        for row in interest_rows:
            receipt_extra.setdefault(
                (str(row["provider_id"]), "financing_cost_observations"), []
            ).append(row)
        exceptions.extend(
            {
                "account_in_provenance": row["account_id"] in accounts,
                "effective_date": row["as_of_date"],
                "fact_type": "financing_cost_observations",
                "mapping_reason": row["mapping_reason"],
                "provider_id": row["provider_id"],
                "record_id": row["record_id"],
                "status": "UNMAPPED",
            }
            for row in interest_rows
        )
        provider_artifacts.extend(interest_artifacts)

    completeness_rows: list[dict[str, Any]] | None = None
    if "event_completeness_declaration" in spec:
        declarations, declaration_artifact = _event_completeness_declaration(
            spec["event_completeness_declaration"], as_of
        )
        nav_values: dict[str, dict[date, Decimal | None]] = defaultdict(dict)
        account_provider: dict[str, str] = {}
        for nav_row in combined.get("nav_observations", []):
            account_ = str(nav_row["account_id"])
            amount_ = nav_row.get("nav")
            nav_values[account_][_day(nav_row["as_of_date"], "nav as_of_date")] = (
                _decimal(amount_["value"], "nav value")
                if isinstance(amount_, Mapping) and amount_.get("status") == "AVAILABLE"
                else None
            )
            account_provider[account_] = str(nav_row["provider_id"])
        try:
            completeness_rows = event_completeness.evaluate(
                declarations,
                flows=combined.get("flows", []),
                change_in_nav_by_provider={
                    provider_id_: _objects(
                        catalog_.get("change_in_nav_observations", []),
                        f"{provider_id_}.change_in_nav_observations",
                    )
                    for provider_id_, catalog_ in catalogs.items()
                },
                nav_values_by_account=nav_values,
                account_provider=account_provider,
                as_of_date=as_of,
                positions=combined.get("positions", []),
                transactions=combined.get("transactions", []),
                closed_dates={
                    str(item["account_id"]): _day(
                        item["closed_date"], "closed_accounts.closed_date"
                    )
                    for provider_id_, catalog_ in catalogs.items()
                    for item in _own_account_items(
                        provider_id_,
                        catalog_,
                        _objects(
                            catalog_.get("closed_accounts", []), "closed_accounts"
                        ),
                        "account_id",
                    )
                },
                empty_position_accounts=sorted(
                    {
                        str(account_id)
                        for provider_id_, catalog_ in catalogs.items()
                        for account_id in _own_account_items(
                            provider_id_,
                            catalog_,
                            list(catalog_.get("empty_position_account_ids", [])),
                            None,
                        )
                    }
                ),
            )
        except event_completeness.EventCompletenessError as exc:
            raise ProviderLedgerError(f"event_completeness: {exc}") from exc
        provider_artifacts.append(declaration_artifact)

    authoritative_strategy_ids = {
        str(row.get("strategy_id"))
        for row in _objects(authority["contract"].get("strategies"), "strategies")
        if row.get("product_requirement") == "REQUIRED"
    }
    _complete_schwab_security_transfer_values(
        combined.get("flows", []),
        catalogs["schwab"],
        catalogs["fidelity"],
        manifests["fidelity"].generation_id,
        {
            account_id
            for account_id, account_assignments in assignments.items()
            if any(
                assignment.get("mapping_status") == "MAPPED"
                and assignment.get("strategy_id") in authoritative_strategy_ids
                for assignment in account_assignments
            )
        },
        financial_cutoff=(
            min(
                as_of,
                _day(
                    _object(run_observation, "run observation")["providers"]["schwab"][
                        "finalized_through"
                    ],
                    "schwab observation finality",
                ),
            )
            if run_observation is not None
            else as_of
        ),
    )
    _validate_current_census_provider_generations(authority, identities, manifests)

    strategy_provider_map = _object(
        spec["strategy_provider_map"], "strategy_provider_map"
    )
    current_source_boundaries: dict[str, date] | None = None
    if run_observation is not None:
        selected_providers = _object(
            _object(run_observation, "run observation")["providers"],
            "run observation providers",
        )
        current_source_boundaries = {}
        for strategy_id in sorted(authoritative_strategy_ids):
            label = f"strategy_provider_map.{strategy_id}"
            if strategy_id not in strategy_provider_map:
                raise ProviderLedgerError(
                    f"{label} required strategy mapping is absent"
                )
            policy = strategy_provider_map[strategy_id]
            provider_id = _text(
                policy
                if isinstance(policy, str)
                else _object(policy, label).get("provider_id"),
                label,
            )
            if provider_id not in manifests or provider_id not in selected_providers:
                raise ProviderLedgerError(
                    f"{label} provider is not a validated selection"
                )
            selection = _object(selected_providers[provider_id], label)
            current_source_boundaries[strategy_id] = min(
                as_of,
                _day(selection.get("finalized_through"), f"{label} source finality"),
            )

    strategy_return_rows, evidence_rows, strategy_artifacts = _strategy_inputs(
        spec["strategy_inputs"],
        provenance,
        as_of,
        strategy_provider_map,
        financial_cutoffs=(
            {
                provider_id: _day(selection["finalized_through"], "provider cutoff")
                for provider_id, selection in run_observation["providers"].items()
            }
            if run_observation is not None
            else None
        ),
        cutoff_findings=exceptions if run_observation is not None else None,
    )
    source_strategy_returns: Sequence[Mapping[str, Any]] = strategy_return_rows
    declared_nav_gaps = _declared_nav_gap_dates_by_provider(manifests)
    source_strategy_returns = _returns_within_declared_nav_gaps(
        source_strategy_returns,
        declared_nav_gaps,
    )
    provider_native_strategy_ids = _provider_native_account_return_strategy_ids(
        _object(authority.get("contract"), "financial MVP contract")
    )
    _validate_provider_native_strategy_evidence(
        evidence_rows,
        provider_native_strategy_ids,
        manifests,
    )
    strategy_names = {
        _text(item.get("strategy_id"), "strategy_id"): _text(
            item.get("name"), "strategy.name"
        )
        for item in _objects(provenance.get("strategies"), "strategies")
    }
    authoritative_provider_ids = {
        provider_id
        for provider_id, source_id in _PROVIDER_SOURCE_SEGMENTS.items()
        if _object(authority["sources"][source_id], source_id).get(
            "product_requirement"
        )
        == "REQUIRED"
    }
    _validate_nav_observation_value_bases(
        combined.get("nav_observations", []),
        authoritative_provider_ids,
        {
            provider_id: {artifact.artifact_id for artifact in manifest.artifacts}
            for provider_id, manifest in manifests.items()
        },
        {
            provider_id: {
                artifact.artifact_id
                for artifact in manifest.artifacts
                if artifact.schema_name
                in _NAV_SOURCE_SCHEMA_NAMES_BY_PROVIDER.get(provider_id, frozenset())
                or artifact.artifact_id
                in _NAV_SOURCE_ARTIFACT_IDS_BY_PROVIDER.get(provider_id, frozenset())
            }
            for provider_id, manifest in manifests.items()
        },
    )
    _validate_nav_observation_moves(
        combined.get("nav_observations", []),
        combined.get("flows", []),
        combined.get("transactions", []),
    )
    account_providers: dict[str, str] = {}
    for row in combined.get("nav_observations", []):
        provider_id = str(row.get("provider_id"))
        if provider_id not in authoritative_provider_ids:
            continue
        known = account_providers.setdefault(str(row.get("account_id")), provider_id)
        if known != provider_id:
            raise ProviderLedgerError("account NAV is claimed by two providers")
    performance_membership, non_performance_epochs = _census_performance_membership(
        assignments,
        _object(authority.get("contract"), "financial MVP contract"),
        account_providers,
        authoritative_strategy_ids,
    )
    broker_returns = _broker_strategy_returns(
        combined.get("nav_observations", []),
        combined.get("flows", []),
        authoritative_provider_ids,
        capital_anchors=combined.get("capital_anchors", []),
        declared_nav_gap_dates_by_provider=declared_nav_gaps,
        performance_membership=performance_membership,
    )
    unobserved_flow_recognitions = _unobserved_flow_recognitions(
        combined.get("nav_observations", []),
        combined.get("flows", []),
        authoritative_provider_ids,
    )
    strategy_returns: Sequence[Mapping[str, Any]] = _merge_account_returns(
        source_strategy_returns,
        broker_returns,
        strategy_names,
        provider_native_strategy_ids=provider_native_strategy_ids,
    )
    funded_boundaries = _funded_account_live_boundaries(
        _object(authority.get("contract"), "financial MVP contract"),
        current_source_boundaries=current_source_boundaries,
    )
    eligible_source_strategy_returns = _account_live_returns_within_funded_boundaries(
        source_strategy_returns,
        funded_boundaries,
    )
    strategy_returns = _account_live_returns_within_funded_boundaries(
        strategy_returns,
        funded_boundaries,
    )
    recomputed_strategy_ids = provider_native_strategy_ids | {
        str(row["strategy_id"]) for row in broker_returns
    }
    superseded_retained_rows = {
        (str(row.get("strategy_id")), str(row.get("date")))
        for row in eligible_source_strategy_returns
        if row.get("evidence_layer") == "ACCOUNT_LIVE"
        and str(row.get("strategy_id")) in recomputed_strategy_ids
    }
    promoted_rows = {
        (str(row.get("strategy_id")), str(row.get("date")))
        for row in strategy_returns
        if row.get("evidence_layer") == "ACCOUNT_LIVE"
        and str(row.get("strategy_id")) in recomputed_strategy_ids
    }
    superseded_retained_return_count = len(superseded_retained_rows)
    promoted_provider_return_count = len(promoted_rows)
    appended_broker_return_count = len(promoted_rows - superseded_retained_rows)
    retained_only_return_count = len(superseded_retained_rows - promoted_rows)
    overlap_checks = _strategy_return_overlap_checks(
        source_strategy_returns,
        broker_returns,
        provider_native_strategy_ids=provider_native_strategy_ids,
    )
    provider_strategy_returns = _portfolio123_provider_returns(
        _object(spec["providers"], "providers")["portfolio123"],
        manifests["portfolio123"],
        evidence_rows,
    )
    if run_observation is not None:
        provider_strategy_returns, cutoff_findings = _returns_within_financial_cutoff(
            provider_strategy_returns,
            "portfolio123",
            min(
                as_of,
                _day(
                    _object(
                        _object(run_observation, "run observation")["providers"],
                        "run observation providers",
                    )["portfolio123"]["finalized_through"],
                    "portfolio123 observation finality",
                ),
            ),
        )
        exceptions.extend(cutoff_findings)
    evidence_rows = _refresh_strategy_evidence(
        [*strategy_returns, *provider_strategy_returns],
        evidence_rows,
        strategy_names,
        {item.provider_id: item for item in identities},
        {provider_id: item.as_of_date for provider_id, item in manifests.items()},
    )
    ibkr_known_accounts = {
        _text(item.get("account_id"), "IBKR account_id")
        for item in _objects(catalogs["ibkr"].get("accounts"), "IBKR accounts")
    }
    ibkr_required_accounts = {
        account_id
        for account_id, account_assignments in assignments.items()
        if account_id in ibkr_known_accounts
        and any(
            assignment.get("mapping_status") == "MAPPED"
            and assignment.get("strategy_id") in authoritative_strategy_ids
            for assignment in account_assignments
        )
    }
    admissions = _admissions(
        combined,
        evidence_rows,
        authoritative_provider_ids,
        authoritative_strategy_ids,
        schwab_flow_coverage=_schwab_flow_coverage(catalogs["schwab"], accounts),
        ibkr_flow_coverage=_ibkr_flow_coverage(
            catalogs["ibkr"],
            ibkr_known_accounts,
            required_accounts=ibkr_required_accounts,
        ),
        matrixport_flow_coverage=_matrixport_flow_coverage(
            manifests["matrixport"],
            catalogs["matrixport"],
            provider_roots["matrixport"],
            {_CSV_FACT_ACCOUNT[_MATRIXPORT]},
        ),
        matrixport_anchor_coverage=(
            # Q1-F: only when the catalog declares hash pins for the base
            # capture does the anchor admission extend past the last anchor.
            # A catalog without the block keeps the N56 window.
            _matrixport_anchor_coverage(
                manifests["matrixport"],
                catalogs["matrixport"],
                provider_roots["matrixport"],
                {_CSV_FACT_ACCOUNT[_MATRIXPORT]},
            )
            if catalogs["matrixport"].get("anchor_coverage") is not None
            else None
        ),
        quantbase_flow_coverage=_quantbase_flow_coverage(
            manifests["quantbase"],
            catalogs["quantbase"],
            provider_roots["quantbase"],
            {_CSV_FACT_ACCOUNT[_QUANTBASE]},
            retired_capture,
        ),
        reserve_nav_windows=reserve_nav_windows,
        unallocated_since={
            account_id: _day(item.get("effective_start"), "unallocated effective_start")
            for account_id, items in assignments.items()
            for item in items
            if item.get("strategy_mapping_disposition") == "CURRENT_POOL_ONLY"
            and item.get("pool_id") == "systematic-capital"
            and item.get("effective_start") not in {None, ""}
        },
    )
    receipt_facts: dict[str, dict[str, list[dict[str, Any]]]] = provider_facts
    if receipt_extra:
        receipt_facts = {
            provider_id: {fact: list(rows) for fact, rows in facts_.items()}
            for provider_id, facts_ in provider_facts.items()
        }
        for (provider_id, fact), rows in sorted(receipt_extra.items()):
            merged = receipt_facts[provider_id].setdefault(fact, [])
            merged.extend(rows)
            # each disposition hashes its rows in order, and the baseline re-derives them from
            # the catalog, which is sorted by this key
            merged.sort(key=_catalog_row_key)
    admit_or_declare, admit_or_declare_bytes = _admit_or_declare_receipt(
        authority,
        identities,
        manifests,
        catalogs,
        receipt_facts,
        provider_strategy_returns,
    )
    fact_counts = []
    for fact_type, rows in sorted(combined.items()):
        rows.sort(key=_catalog_row_key)
        fact_counts.append(
            {
                "fact_type": fact_type,
                "mapped_count": sum(
                    item.get("mapping_status") == "MAPPED" for item in rows
                ),
                "record_count": len(rows),
                "unmapped_count": sum(
                    item.get("mapping_status") != "MAPPED" for item in rows
                ),
            }
        )
    catalog: dict[str, Any] = {
        "admissions": [item.to_dict() for item in admissions],
        "as_of_date": as_of.isoformat(),
        "capital_anchors": combined.get("capital_anchors", []),
        "catalog_schema_version": CATALOG_SCHEMA_VERSION,
        "corporate_actions": combined.get("corporate_actions", []),
        "fact_counts": fact_counts,
        "financing_cost_observations": combined.get("financing_cost_observations", []),
        "financing_liability_observations": combined.get(
            "financing_liability_observations", []
        ),
        "flows": combined.get("flows", []),
        "leverage_exposure_observations": combined.get(
            "leverage_exposure_observations", []
        ),
        "nav_observations": combined.get("nav_observations", []),
        "positions": combined.get("positions", []),
        "provider_coverage": provider_coverage,
        "provider_generations": [
            {
                **item.to_dict(),
                "generation_as_of_date": manifests[
                    item.provider_id
                ].as_of_date.isoformat(),
            }
            for item in identities
        ],
        "provider_strategy_returns": provider_strategy_returns,
        "quality_findings": sorted(
            exceptions,
            key=lambda item: (
                str(item["provider_id"]),
                str(item["fact_type"]),
                str(item["record_id"]),
            ),
        ),
        "reconciliation_checks": [
            {
                "check_id": "all-current-providers-present",
                "provider_count": len(identities),
                "status": "PASS"
                if len(identities) == len(_PROVIDER_CATALOGS)
                else "FAIL",
            },
            {
                "check_id": "strategy-evidence-is-canonical-input",
                "strategy_count": len(evidence_rows),
                "status": "PASS",
            },
            {
                "appended_broker_return_count": appended_broker_return_count,
                "check_id": "broker-nav-rollforward",
                "promoted_provider_return_count": promoted_provider_return_count,
                "recomputed_strategy_ids": sorted(recomputed_strategy_ids),
                "retained_only_return_count": retained_only_return_count,
                "status": "PASS",
                "superseded_retained_return_count": (superseded_retained_return_count),
            },
            {
                "check_id": "strategy-return-funded-membership",
                "non_performance_epochs": non_performance_epochs,
                "status": "PASS",
            },
            {
                "check_id": "strategy-return-flow-recognition",
                "status": "PASS",
                "unobserved_recognition_flow_count": len(unobserved_flow_recognitions),
                "unobserved_recognition_flow_record_ids": (
                    unobserved_flow_recognitions
                ),
            },
            *overlap_checks,
        ],
        "securities": sorted(
            [
                {**item, "provider_id": provider_id}
                for provider_id, provider_catalog in catalogs.items()
                for item in _objects(
                    provider_catalog.get("securities", []), f"{provider_id}.securities"
                )
            ],
            key=lambda item: (str(item["provider_id"]), str(item.get("security_id"))),
        ),
        "strategy_evidence": evidence_rows,
        "strategy_returns": strategy_returns,
        "transactions": combined.get("transactions", []),
    }
    if (
        completeness_rows is not None
    ):  # absent otherwise: ids of other specs do not move
        catalog["event_completeness"] = completeness_rows
    if fx_rates is not None:
        catalog["portfolio_fx_generation"] = {
            "generation_id": fx_rates[0],
            "selection": "OWNER_SELECTED_YAHOO_DAILY_CLOSE_FOR_MATRIXPORT",
        }
    catalog_bytes = canonical_json_bytes(catalog)
    catalog_artifact = SourceArtifact(
        artifact_id="normalized/provider-ledger.json",
        sha256=hashlib.sha256(catalog_bytes).hexdigest(),
        size_bytes=len(catalog_bytes),
        as_of_date=as_of,
        schema_name="provider-ledger-catalog",
        schema_version=str(CATALOG_SCHEMA_VERSION),
    )
    receipt_artifact = SourceArtifact(
        artifact_id="normalized/admit-or-declare-receipt.json",
        sha256=hashlib.sha256(admit_or_declare_bytes).hexdigest(),
        size_bytes=len(admit_or_declare_bytes),
        as_of_date=as_of,
        schema_name="provider-admission-receipt",
        schema_version=str(ADMIT_OR_DECLARE_SCHEMA_VERSION),
    )
    generation_as_of = _generation_as_of_date(
        as_of,
        (
            *provider_artifacts,
            *strategy_artifacts,
            provenance_artifact,
        ),
    )
    manifest = GenerationManifest.build(
        as_of_date=generation_as_of,
        adapter=AdapterIdentity(
            name="quant-engine-provider-ledger", version=ADAPTER_VERSION
        ),
        coverage=CoverageClaim(
            status=CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY,
            boundary="exact configured local provider generations and strategy evidence; upstream gaps are preserved per provider",
            fact_types=tuple(
                sorted(
                    {
                        *combined,
                        "admit_or_declare_receipt",
                        "strategy_evidence",
                        "strategy_returns",
                    }
                )
            ),
            observed_start=min(
                artifact.as_of_date
                for artifact in (
                    *provider_artifacts,
                    *strategy_artifacts,
                    provenance_artifact,
                )
            ),
            observed_end=as_of,
        ),
        artifacts=(
            provenance_artifact,
            *provider_artifacts,
            *strategy_artifacts,
            catalog_artifact,
            receipt_artifact,
        ),
        verification=VerificationStatus.VERIFIED,
    )
    if admit_or_declare["admission_gate_status"] != "PASS":
        raise ProviderLedgerError("admit-or-declare gate did not pass")
    if (
        retired_capture is not None
        and manifest.generation_id != retired_capture["generation_id"]
    ):
        raise ProviderLedgerError(
            "rebuilt ledger is not the published one that proved the retired capture"
        )
    return catalog, manifest, catalog_bytes, admit_or_declare_bytes


def stage_candidate(
    spec_path: Path, output_root_override: Path | None = None
) -> dict[str, object]:
    """Stage immutable output without advancing an authority pointer."""

    spec = _load_spec(spec_path)
    output_root = (
        output_root_override.resolve()
        if output_root_override is not None
        else Path(_text(spec["output_root"], "output_root")).resolve()
    )
    catalog, manifest, catalog_bytes, admit_or_declare_bytes = build_catalog(spec_path)
    final = output_root / "generations" / manifest.generation_id
    if final.exists():
        if final.is_symlink() or not final.is_dir():
            raise ProviderLedgerError("provider-ledger generation path conflicts")
        if (
            (final / "provider-ledger.json").read_bytes() != catalog_bytes
            or (final / "admit-or-declare-receipt.json").read_bytes()
            != admit_or_declare_bytes
            or (final / "generation.json").read_bytes() != manifest.to_json_bytes()
        ):
            raise ProviderLedgerError("provider-ledger generation differs")
    else:
        final.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=".provider-ledger-", dir=final.parent))
        try:
            (temporary / "provider-ledger.json").write_bytes(catalog_bytes)
            (temporary / "admit-or-declare-receipt.json").write_bytes(
                admit_or_declare_bytes
            )
            (temporary / "generation.json").write_bytes(manifest.to_json_bytes())
            rename_directory_with_retry(temporary, final)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return {
        "admit_or_declare_sha256": hashlib.sha256(admit_or_declare_bytes).hexdigest(),
        "fact_counts": catalog["fact_counts"],
        "generation_id": manifest.generation_id,
        "manifest_sha256": hashlib.sha256(manifest.to_json_bytes()).hexdigest(),
        "published": False,
        "state": "STAGED",
    }


def verify_candidate(
    spec_path: Path,
    generation_id: str,
    output_root_override: Path | None = None,
) -> dict[str, object]:
    spec = _load_spec(spec_path)
    output_root = (
        output_root_override.resolve()
        if output_root_override is not None
        else Path(_text(spec["output_root"], "output_root")).resolve()
    )
    _, manifest, catalog_bytes, admit_or_declare_bytes = build_catalog(spec_path)
    if manifest.generation_id != generation_id:
        raise ProviderLedgerError("rebuilt provider-ledger generation differs")
    generation_root = output_root / "generations" / generation_id
    catalog_path = _exact_file(
        generation_root, Path("provider-ledger.json"), "staged provider-ledger catalog"
    )
    receipt_path = _exact_file(
        generation_root,
        Path("admit-or-declare-receipt.json"),
        "staged admit-or-declare receipt",
    )
    manifest_path = _exact_file(
        generation_root, Path("generation.json"), "staged provider-ledger manifest"
    )
    if catalog_path.read_bytes() != catalog_bytes:
        raise ProviderLedgerError("staged provider-ledger catalog differs")
    if receipt_path.read_bytes() != admit_or_declare_bytes:
        raise ProviderLedgerError("staged admit-or-declare receipt differs")
    if manifest_path.read_bytes() != manifest.to_json_bytes():
        raise ProviderLedgerError("staged provider-ledger manifest differs")
    return {
        "generation_id": generation_id,
        "state": "VERIFIED_STAGED",
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    stage = sub.add_parser("stage")
    stage.add_argument("--spec", type=Path, required=True)
    stage.add_argument("--output-root", type=Path)
    verify = sub.add_parser("verify")
    verify.add_argument("--spec", type=Path, required=True)
    verify.add_argument("--generation-id", required=True)
    verify.add_argument("--output-root", type=Path)
    return parser


def main() -> int:
    args = _parser().parse_args()
    refused = check_entry_interpreter("the provider ledger", "provider-ledger")
    if refused is not None:
        return refused
    result = (
        stage_candidate(args.spec, args.output_root)
        if args.command == "stage"
        else verify_candidate(args.spec, args.generation_id, args.output_root)
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
