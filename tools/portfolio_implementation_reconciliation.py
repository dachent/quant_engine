"""Reconcile strategy/model instructions to broker-account implementation.

This builder is local and read-only. It keeps model/provider instructions,
connected live books, and broker executions as separate evidence layers. Raw
account and provider identifiers are used only for exact joins in memory and
are never emitted in the result.
"""

from __future__ import annotations

import argparse
import sys
import copy
import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
from pathlib import Path
import re
import statistics
from typing import Any, Collection, Final, Iterable, Mapping, Sequence, cast
from xml.etree import ElementTree

import pyarrow.parquet as parquet  # type: ignore[import-untyped]

from quant_engine.core import (
    is_nyse_trading_day,
    InterpreterRefusal,
    last_nyse_trading_day,
    require_current_interpreter,
)
from quant_engine.core.contracts import canonical_json_bytes
from portfolio_alpha_range import single_factor_range
from quant_engine.portfolio_ledger import decimal_text

from portfolio_strategy_history import (
    _cell,
    _excel_date,
    _xlsx_rows,
)


#: Version 2 adds the governed account leg (QC-1 N66).  A version-1 contract is
#: sealed: it keeps its bytes and the report reads it by its declared window.
SCHEMA_VERSION: Final = 2
BUILDER_VERSION: Final = "1.4.0"
#: Owner ruling (2026-10-10): the TT portfolio mix has not changed since
#: inception, so the six selected components and their equal weights are pinned
#: by the governed source manifest, not by any workbook vintage. The workbook is
#: therefore an optional independent diagnostic, never a reconciliation gate.
TT_COMPONENT_WEIGHT_AUTHORITY: Final = (
    "OWNER_STATEMENT_CONSTANT_MIX_SINCE_INCEPTION_2026_10_10"
)
ACCOUNT_LEG_BASIS: Final = "BASELINE_ACCOUNT_LIVE"
ACCOUNT_LEG_SERIES_SCHEMA: Final = "ordered-date-return/1"
ACCOUNT_LEG_TOLERANCE: Final = 1e-8
TRADE_SIDES: Final = frozenset({"BUY", "SELL"})
INSUFFICIENT_EXACT_COMMON_DATA: Final = (
    "accepted as_of leaves insufficient exact-common data"
)
UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT: Final = "UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT"
UNAVAILABLE_POLICY_NOT_ADMITTED: Final = "UNAVAILABLE_POLICY_NOT_ADMITTED"
_TICKER_ENTRY = re.compile(r"(?:^|\s)([^\s|]+):USA\|")
_P123_HAR_PROVENANCE_FIELDS: Final = frozenset(
    {"_entity_id", "_entity_type", "_source_artifact", "_source_row", "_transport"}
)


# The model in every reconciliation is the model's own record; a COPY_RECORD (the
# owner's P123 copy, account-side) never reaches a model field.
MODEL_EXCLUDED_LAYERS: Final = ("COPY_RECORD",)


class ImplementationReconciliationError(ValueError):
    """Source evidence or a requested reconciliation violates the contract."""


def _insufficient_exact_common_data() -> ImplementationReconciliationError:
    return ImplementationReconciliationError(INSUFFICIENT_EXACT_COMMON_DATA)


def require_model_through_as_of(
    strategy_id: str, model_end: date | None, accepted_as_of: date
) -> None:
    """A model that ends before the as-of would silently shorten every window built from it.

    The as-of is the cycle's pinned cutoff. A cutoff that is not a trading day (a weekend or a regular NYSE
    closure) is held to the last trading day before it.
    """

    expected = last_nyse_trading_day(accepted_as_of)
    if model_end is None or model_end < expected:
        ended = "has no dated rows" if model_end is None else f"ends {model_end}"
        raise ImplementationReconciliationError(
            f"{strategy_id}: the model {ended}, before the as-of {accepted_as_of} "
            f"(expected through {expected}): the source is stale, recapture it through the as-of"
        )


@dataclass(frozen=True)
class TradeEvent:
    observed: date
    symbol: str
    side: str
    quantity: Decimal | None = None
    price: Decimal | None = None
    fees: Decimal | None = None


def _sha256(path: Path) -> tuple[str, int]:
    if path.is_symlink() or not path.is_file():
        raise ImplementationReconciliationError(
            f"source must be a regular file: {path}"
        )
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _source(path: Path, source_id: str) -> dict[str, object]:
    digest, size = _sha256(path)
    return {
        "filename": path.name,
        "sha256": digest,
        "size_bytes": size,
        "source_id": source_id,
    }


def _grizzly_manual_history_rows(
    path: Path,
    source_id: str,
    *,
    accepted_as_of: date,
) -> tuple[list[dict[str, Any]], dict[str, object]]:
    source = _source(path, source_id)
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle)
            required = {
                "Action",
                "Buy & Hold",
                "Date (ET)",
                "Model",
                "PnL %",
                "SPX",
            }
            if not required <= set(reader.fieldnames or ()):
                raise ImplementationReconciliationError(
                    "Grizzly trade-history headers differ"
                )
            raw_rows = list(reader)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise ImplementationReconciliationError(
            "Grizzly trade history is invalid"
        ) from exc

    rows: list[dict[str, Any]] = []
    for raw in raw_rows:
        timestamp = str(raw.get("Date (ET)") or "").strip()
        if timestamp.endswith(" ET"):
            timestamp = timestamp[:-3]
        try:
            observed = datetime.strptime(timestamp, "%Y-%m-%d %H:%M")
        except ValueError as exc:
            raise ImplementationReconciliationError(
                "Grizzly trade-history timestamp is invalid"
            ) from exc
        if observed.date() > accepted_as_of:
            continue
        action = str(raw.get("Action") or "").strip().upper()
        if action not in {"BUY", "REBUY", "SELL"}:
            raise ImplementationReconciliationError(
                "Grizzly trade-history action differs"
            )
        model = _decimal(raw.get("Model"))
        spx = _decimal(raw.get("SPX"))
        buy_and_hold = _decimal(raw.get("Buy & Hold"))
        if (
            model is None
            or spx is None
            or buy_and_hold is None
            or model <= 0
            or spx <= 0
        ):
            raise ImplementationReconciliationError(
                "Grizzly trade-history level is invalid"
            )
        pnl_text = str(raw.get("PnL %") or "").strip()
        pnl_value = _decimal(pnl_text) if pnl_text else None
        rows.append(
            {
                "action": action,
                "buy_and_hold": buy_and_hold,
                "model": model,
                "observed": observed,
                "pnl_fraction": (
                    pnl_value / Decimal(100) if pnl_value is not None else None
                ),
                "spx": spx,
            }
        )
    if (
        len(rows) < 100
        or rows != sorted(rows, key=lambda item: item["observed"])
        or len({item["observed"] for item in rows}) != len(rows)
    ):
        raise _insufficient_exact_common_data()
    return rows, source


def _grizzly_manual_histories(
    blended_path: Path,
    live_path: Path,
    *,
    accepted_as_of: date,
) -> tuple[list[dict[str, Any]], dict[str, object], list[dict[str, object]]]:
    blended, blended_source = _grizzly_manual_history_rows(
        blended_path,
        "grizzlybulls-all-backtest-live-trade-history",
        accepted_as_of=accepted_as_of,
    )
    live, live_source = _grizzly_manual_history_rows(
        live_path,
        "grizzlybulls-live-only-trade-history",
        accepted_as_of=accepted_as_of,
    )
    by_timestamp = {item["observed"]: item for item in blended}
    exact_overlap = [
        item for item in live if by_timestamp.get(item["observed"]) == item
    ]
    missing = [item for item in live if item["observed"] not in by_timestamp]
    differing = [
        item
        for item in live
        if item["observed"] in by_timestamp and by_timestamp[item["observed"]] != item
    ]
    if (
        differing
        or len(missing) > 1
        or (missing and (missing[0] != live[0] or missing[0]["action"] != "BUY"))
        or live[-1]["observed"] != blended[-1]["observed"]
        or len(exact_overlap) != len(live) - len(missing)
    ):
        raise ImplementationReconciliationError(
            "Grizzly bounded all-history and live-only files are inconsistent"
        )
    sell_rows = [item for item in blended if item["action"] == "SELL"]
    if len(sell_rows) < 50 or any(item["pnl_fraction"] is None for item in sell_rows):
        raise _insufficient_exact_common_data()
    validation = {
        "all_history_observations": len(blended),
        "all_history_observed_start": blended[0]["observed"].isoformat(),
        "exact_live_overlap_observations": len(exact_overlap),
        "last_trade_timestamp": blended[-1]["observed"].isoformat(),
        "live_initialization_rows_not_repeated_in_all_history": len(missing),
        "live_only_observations": len(live),
        "live_only_observed_start": live[0]["observed"].isoformat(),
        "realized_model_return_observations": len(sell_rows),
        "status": "CONSISTENT_EXCEPT_LIVE_INITIALIZATION_ROW",
    }
    return blended, validation, [blended_source, live_source]


def _json(path: Path, name: str) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ImplementationReconciliationError(f"{name} is unavailable")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ImplementationReconciliationError(f"{name} is invalid") from exc
    if not isinstance(value, dict):
        raise ImplementationReconciliationError(f"{name} must be an object")
    return value


def _decimal(value: object | None) -> Decimal | None:
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise ImplementationReconciliationError(
            f"numeric evidence is invalid: {value}"
        ) from exc
    if not result.is_finite():
        raise ImplementationReconciliationError("numeric evidence must be finite")
    return result


def _float(value: object | None, name: str) -> float:
    accepted = _decimal(value)
    if accepted is None:
        raise ImplementationReconciliationError(f"{name} is unavailable")
    return float(accepted)


def _artifact(manifest: Mapping[str, Any], artifact_id: str) -> Mapping[str, Any]:
    matches = [
        item
        for item in manifest.get("artifacts", [])
        if isinstance(item, dict) and item.get("artifact_id") == artifact_id
    ]
    if len(matches) != 1:
        raise ImplementationReconciliationError(
            f"manifest artifact is not unique: {artifact_id}"
        )
    return matches[0]


def _verify_artifact(
    path: Path, manifest: Mapping[str, Any], artifact_id: str
) -> dict[str, object]:
    expected = _artifact(manifest, artifact_id)
    digest, size = _sha256(path)
    if (digest, size) != (expected.get("sha256"), expected.get("size_bytes")):
        raise ImplementationReconciliationError(
            f"source differs from manifest: {artifact_id}"
        )
    return {
        "artifact_id": artifact_id,
        "filename": path.name,
        "sha256": digest,
        "size_bytes": size,
    }


def p123_provider_return_policy(
    provider_ledger_generation: Path, *, accepted_as_of: date
) -> dict[str, Any] | None:
    """Prove the selected receipt's explicit zero P123 return admission.

    This is a comparison disposition, not an exemption for missing broker
    evidence. Its authority is the existing manifest-bound #303 receipt.
    """
    manifest_path = provider_ledger_generation / "generation.json"
    manifest = _json(manifest_path, "provider-ledger manifest")
    if manifest.get("verification") != "VERIFIED":
        raise ImplementationReconciliationError("provider ledger is not verified")
    ledger_path = provider_ledger_generation / "provider-ledger.json"
    _verify_artifact(ledger_path, manifest, "normalized/provider-ledger.json")
    ledger = _json(ledger_path, "provider ledger")
    if _returns(
        ledger.get("provider_strategy_returns", []),
        strategy_id="p123-ai-factor",
        exclude_layers=MODEL_EXCLUDED_LAYERS,
        accepted_as_of=accepted_as_of,
    ):
        return None
    receipt_path = provider_ledger_generation / "admit-or-declare-receipt.json"
    receipt_identity = _verify_artifact(
        receipt_path, manifest, "normalized/admit-or-declare-receipt.json"
    )
    receipt = _json(receipt_path, "provider admission receipt")
    if (
        receipt.get("schema_version") != 1
        or receipt.get("receipt_type") != "PROVIDER_ADMIT_OR_DECLARE_V1"
        or receipt.get("admission_gate_status") != "PASS"
    ):
        raise ImplementationReconciliationError(
            "P123 comparison admission receipt differs"
        )
    all_dispositions = receipt.get("dispositions")
    if not isinstance(all_dispositions, list) or hashlib.sha256(
        canonical_json_bytes(all_dispositions)
    ).hexdigest() != receipt.get("disposition_sha256"):
        raise ImplementationReconciliationError(
            "P123 comparison disposition digest differs"
        )
    dispositions = [
        row
        for row in all_dispositions
        if isinstance(row, dict) and row.get("provider_id") == "portfolio123"
    ]
    if not dispositions or any(
        row.get("action") != "EXCLUDE"
        or row.get("materialized_record_count") != 0
        or row.get("target_facts") != []
        for row in dispositions
    ):
        raise ImplementationReconciliationError(
            "P123 comparison lacks explicit zero admission"
        )
    selected = [
        row
        for row in receipt.get("provider_generations", [])
        if isinstance(row, dict) and row.get("provider_id") == "portfolio123"
    ]
    catalog_selected = [
        row
        for row in ledger.get("provider_generations", [])
        if isinstance(row, dict) and row.get("provider_id") == "portfolio123"
    ]
    if (
        len(selected) != 1
        or len(catalog_selected) != 1
        or any(
            selected[0].get(field) != catalog_selected[0].get(field)
            for field in ("generation_id", "manifest_sha256", "catalog_sha256")
        )
    ):
        raise ImplementationReconciliationError(
            "P123 comparison selected generation differs"
        )
    provider = selected[0]
    provider_artifact = _artifact(manifest, "providers/portfolio123/generation.json")
    if provider.get("manifest_sha256") != provider_artifact.get("sha256"):
        raise ImplementationReconciliationError(
            "P123 comparison provider manifest differs"
        )
    contract_raw = receipt.get("contract_raw_sha256")
    contract_semantic = receipt.get("contract_semantic_sha256")
    source_segment_sha = provider.get("source_segment_sha256")
    for digest in (
        contract_raw,
        contract_semantic,
        source_segment_sha,
        provider.get("generation_id"),
        provider.get("manifest_sha256"),
        manifest.get("generation_id"),
    ):
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ImplementationReconciliationError(
                "P123 comparison authority identity differs"
            )
    # The producer (provider_ledger) binds authority_ref to the contract
    # *semantic* sha256; the receipt carries both digests so the consumer can
    # verify the pair without re-deriving either.
    expected_authority = f"contract:{contract_semantic}#source_segments/portfolio123-model-generation;issue:303"
    for disposition in dispositions:
        if (
            disposition.get("source_segment_id") != "portfolio123-model-generation"
            or disposition.get("source_segment_sha256") != source_segment_sha
            or disposition.get("policy_id") != "PROVIDER_ADMIT_OR_DECLARE_V1"
            or disposition.get("policy_version") != "1"
            or disposition.get("policy_owner") != "PRODUCT_OWNER_GOVERNING_ISSUE_303"
            or disposition.get("authority_ref") != expected_authority
        ):
            raise ImplementationReconciliationError(
                "P123 comparison policy authority differs"
            )
        try:
            start = date.fromisoformat(str(disposition.get("policy_effective_start")))
            raw_end = disposition.get("policy_effective_end")
            end = date.fromisoformat(str(raw_end)) if raw_end is not None else None
        except ValueError as exc:
            raise ImplementationReconciliationError(
                "P123 comparison policy interval differs"
            ) from exc
        if accepted_as_of < start or (end is not None and accepted_as_of > end):
            raise ImplementationReconciliationError(
                "P123 comparison policy is not current"
            )
    return_classes = [
        row
        for row in dispositions
        if row.get("item_kind") == "PRODUCT_DATA_CLASS"
        and row.get("data_class") == "PROVIDER_LIVE_RETURN"
        and row.get("item_id") == "PROVIDER_LIVE_RETURN"
    ]
    # The producer's exclusion-reason vocabulary for an unmaterialized or
    # unconsumed return class; the comparison requires an explicit exclusion
    # reason, not one specific literal.
    exclusion_reasons = {
        "NO_CURRENT_PRODUCT_CONSUMER",
        "REQUIRED_DATA_CLASS_NOT_MATERIALIZED",
    }
    if (
        len(return_classes) != 1
        or return_classes[0].get("reason") not in exclusion_reasons
    ):
        raise ImplementationReconciliationError(
            "P123 comparison lacks return-class exclusion"
        )
    return_class = return_classes[0]
    return {
        "provider_id": "portfolio123",
        "source_segment_id": "portfolio123-model-generation",
        "data_class": "PROVIDER_LIVE_RETURN",
        "authority_issue": 303,
        "policy_id": return_class["policy_id"],
        "policy_version": return_class["policy_version"],
        "policy_owner": return_class["policy_owner"],
        "policy_effective_start": return_class["policy_effective_start"],
        "policy_effective_end": return_class["policy_effective_end"],
        "admitted_item_count": 0,
        "disposition": return_class["action"],
        "reason": return_class["reason"],
        "materialized_record_count": return_class["materialized_record_count"],
        "authority_ref": return_class["authority_ref"],
        "contract_raw_sha256": contract_raw,
        "contract_semantic_sha256": contract_semantic,
        "source_segment_sha256": source_segment_sha,
        "provider_generation_id": provider["generation_id"],
        "provider_manifest_sha256": provider["manifest_sha256"],
        "provider_ledger_generation_id": manifest["generation_id"],
        "provider_ledger_manifest_sha256": _sha256(manifest_path)[0],
        "provider_admission_receipt_sha256": receipt_identity["sha256"],
        "provider_admission_receipt_size_bytes": receipt_identity["size_bytes"],
    }


def _compound(values: Iterable[float]) -> float:
    result = 1.0
    for value in values:
        if not math.isfinite(value) or value <= -1:
            raise ImplementationReconciliationError("return observation is invalid")
        result *= 1.0 + value
    return result - 1.0


def _relative_drawdown(model: Sequence[float], actual: Sequence[float]) -> float:
    ratio = 1.0
    high = 1.0
    drawdown = 0.0
    for model_return, actual_return in zip(model, actual, strict=True):
        ratio *= (1.0 + actual_return) / (1.0 + model_return)
        high = max(high, ratio)
        drawdown = min(drawdown, ratio / high - 1.0)
    return drawdown


def _periods_per_year(common: Sequence[date]) -> int:
    """Periods a year the common dates carry (#904 item 7), the attribution rule.

    365 when the dates include weekends (calendar-daily), otherwise the observed
    trading dates a year, the exchange-calendar 252 kept within 2%; windows under
    four weeks keep 252 (a calendar cannot be read from them).
    """

    span_days = (common[-1] - common[0]).days
    if span_days < 28:
        return 252
    observed = min(max(round((len(common) - 1) * 365 / span_days), 1), 366)
    weekend = sum(1 for day in common if day.weekday() >= 5)
    if weekend * 5 >= len(common):
        # calendar-daily only when the dates are dense enough to be daily at all; a
        # sparse series (every five days, weekly) keeps its own observed frequency
        return 365 if len(common) >= 0.8 * 365 * span_days / 365 else observed
    return 252 if abs(observed - 252) <= 252 * 0.02 else observed


def relative_metrics(
    model: Mapping[date, float],
    actual: Mapping[date, float],
    *,
    accepted_as_of: date,
) -> dict[str, Any]:
    common = sorted(
        observed for observed in set(model) & set(actual) if observed <= accepted_as_of
    )
    if len(common) < 2:
        raise _insufficient_exact_common_data()
    model_values = [model[observed] for observed in common]
    actual_values = [actual[observed] for observed in common]
    active = [
        actual_value - model_value
        for model_value, actual_value in zip(model_values, actual_values, strict=True)
    ]
    model_cumulative = _compound(model_values)
    actual_cumulative = _compound(actual_values)
    periods = _periods_per_year(common)
    tracking_error = statistics.stdev(active) * math.sqrt(periods)
    information_ratio = (
        statistics.fmean(active) / statistics.stdev(active) * math.sqrt(periods)
        if statistics.stdev(active) > 0
        else None
    )
    model_variance = statistics.variance(model_values)
    beta = (
        statistics.covariance(actual_values, model_values) / model_variance
        if model_variance > 0
        else None
    )
    correlation = (
        statistics.correlation(actual_values, model_values)
        if model_variance > 0 and statistics.variance(actual_values) > 0
        else None
    )
    up = [
        (model_value, actual_value)
        for model_value, actual_value in zip(model_values, actual_values, strict=True)
        if model_value > 0
    ]
    down = [
        (model_value, actual_value)
        for model_value, actual_value in zip(model_values, actual_values, strict=True)
        if model_value < 0
    ]
    up_capture = (
        statistics.fmean(value[1] for value in up)
        / statistics.fmean(value[0] for value in up)
        if up and statistics.fmean(value[0] for value in up) != 0
        else None
    )
    down_capture = (
        statistics.fmean(value[1] for value in down)
        / statistics.fmean(value[0] for value in down)
        if down and statistics.fmean(value[0] for value in down) != 0
        else None
    )
    return {
        "account_cumulative_return": actual_cumulative,
        "account_minus_model_cumulative": actual_cumulative - model_cumulative,
        "annualized_tracking_error": tracking_error,
        "alpha_to_model_annualized": (
            None
            if beta is None
            else (
                statistics.fmean(actual_values) - beta * statistics.fmean(model_values)
            )
            * periods
        ),
        "alpha_to_model_range_95": single_factor_range(
            actual_values, model_values, periods
        ),
        "beta_to_model": beta,
        "daily_return_correlation": correlation,
        "down_capture": down_capture,
        "information_ratio": information_ratio,
        "model_cumulative_return": model_cumulative,
        "observations": len(common),
        "observed_end": common[-1].isoformat(),
        "observed_start": common[0].isoformat(),
        "relative_drawdown": _relative_drawdown(model_values, actual_values),
        "status": "TESTED_EXACT_COMMON_DATES",
        "up_capture": up_capture,
    }


def _returns(
    rows: Sequence[Mapping[str, Any]],
    *,
    strategy_id: str,
    evidence_layer: str | None = None,
    exclude_layers: Collection[str] = (),
    accepted_as_of: date,
) -> dict[date, float]:
    result: dict[date, float] = {}
    for row in rows:
        if row.get("strategy_id") != strategy_id:
            continue
        if evidence_layer is not None and row.get("evidence_layer") != evidence_layer:
            continue
        if row.get("evidence_layer") in exclude_layers:
            continue
        observed = date.fromisoformat(str(row.get("date") or ""))
        if observed > accepted_as_of:
            continue
        value = _float(row.get("return"), f"{strategy_id} return")
        if observed in result and result[observed] != value:
            raise ImplementationReconciliationError(
                f"strategy returns conflict: {strategy_id} {observed}"
            )
        result[observed] = value
    return result


def governed_account_rows(
    rows: Sequence[Mapping[str, Any]],
    *,
    strategy_id: str,
    accepted_as_of: date,
) -> list[dict[str, str]]:
    """The strategy's ACCOUNT_LIVE rows through the boundary, in digest form.

    This is the ordered-date-return/1 row shape: one canonical decimal text per
    date, so two ledger vintages of one series differ in digest only when their
    bytes differ, and the values are compared separately.
    """

    by_date: dict[str, str] = {}
    for row in rows:
        if (
            row.get("strategy_id") != strategy_id
            or row.get("evidence_layer") != "ACCOUNT_LIVE"
        ):
            continue
        observed = date.fromisoformat(str(row.get("date") or ""))
        if observed > accepted_as_of:
            continue
        by_date[observed.isoformat()] = decimal_text(Decimal(str(row.get("return"))))
    return [{"date": item, "return": by_date[item]} for item in sorted(by_date)]


def account_series_sha256(rows: Sequence[Mapping[str, str]]) -> str:
    return hashlib.sha256(
        (
            json.dumps(
                list(rows), sort_keys=True, separators=(",", ":"), ensure_ascii=True
            )
            + "\n"
        ).encode("utf-8")
    ).hexdigest()


def account_leg(
    rows: Sequence[Mapping[str, Any]],
    *,
    strategy_id: str,
    accepted_as_of: date,
    window_start: str,
    window_end: str,
    figure: float,
    compared_observations: int,
    error: type[Exception],
) -> dict[str, Any]:
    """Bind a published account return to the governed account-live series.

    The governed series (BASELINE_ACCOUNT_LIVE) is the only account leg of a
    strategy window.  The published figure must equal that series compounded
    over every governed date in the window it declares; a figure that does not
    is a second account return for the same window and is not published.
    """

    series = governed_account_rows(
        rows, strategy_id=strategy_id, accepted_as_of=accepted_as_of
    )
    in_window = [item for item in series if window_start <= item["date"] <= window_end]
    governed = (
        _compound(float(item["return"]) for item in in_window) if in_window else None
    )
    if governed is None or abs(governed - figure) > ACCOUNT_LEG_TOLERANCE:
        raise error(
            "account return differs from the governed account-live series: "
            f"{strategy_id} {window_start}..{window_end}"
        )
    return {
        "basis": ACCOUNT_LEG_BASIS,
        "compared_observations": compared_observations,
        "cumulative_return": figure,
        "series_schema": ACCOUNT_LEG_SERIES_SCHEMA,
        "series_sha256": account_series_sha256(series),
        "window_end": window_end,
        "window_observations": len(in_window),
        "window_start": window_start,
    }


def with_account_leg(
    row: Mapping[str, Any],
    ledger_rows: Sequence[Mapping[str, Any]],
    *,
    strategy_id: str,
    accepted_as_of: date,
    model_basis: str | None = None,
) -> dict[str, Any]:
    """Return the strategy row with its governed account leg and basis labels."""

    metrics = dict(row["return_reconciliation"])
    if metrics.get("status") == UNAVAILABLE_POLICY_NOT_ADMITTED:
        summary = row["account_live_return_summary"]
        leg = account_leg(
            ledger_rows,
            strategy_id=strategy_id,
            accepted_as_of=accepted_as_of,
            window_start=str(summary["observed_start"]),
            window_end=str(summary["observed_end"]),
            figure=float(summary["cumulative_return"]),
            compared_observations=int(summary["observations"]),
            error=ImplementationReconciliationError,
        )
        return {**row, "account_leg": leg}
    leg = account_leg(
        ledger_rows,
        strategy_id=strategy_id,
        accepted_as_of=accepted_as_of,
        window_start=str(metrics["observed_start"]),
        window_end=str(metrics["observed_end"]),
        figure=float(metrics["account_cumulative_return"]),
        compared_observations=int(metrics["observations"]),
        error=ImplementationReconciliationError,
    )
    metrics["account_basis"] = ACCOUNT_LEG_BASIS
    if model_basis is not None:
        metrics["model_basis"] = model_basis
    return {**row, "account_leg": leg, "return_reconciliation": metrics}


def _aggregate_events(events: Iterable[TradeEvent]) -> list[TradeEvent]:
    grouped: dict[tuple[date, str, str], list[TradeEvent]] = {}
    for event in events:
        if event.side not in TRADE_SIDES or not event.symbol:
            continue
        grouped.setdefault((event.observed, event.symbol, event.side), []).append(event)
    result = []
    for (observed, symbol, side), rows in sorted(grouped.items()):
        quantities = [row.quantity for row in rows if row.quantity is not None]
        fees = [row.fees for row in rows if row.fees is not None]
        priced = [
            row for row in rows if row.price is not None and row.quantity is not None
        ]
        total_quantity = sum(quantities, Decimal(0)) if quantities else None
        price = None
        if priced:
            denominator = sum(
                (abs(row.quantity or Decimal(0)) for row in priced), Decimal(0)
            )
            if denominator:
                price = (
                    sum(
                        (
                            abs(row.quantity or Decimal(0)) * (row.price or Decimal(0))
                            for row in priced
                        ),
                        Decimal(0),
                    )
                    / denominator
                )
        result.append(
            TradeEvent(
                observed,
                symbol,
                side,
                total_quantity,
                price,
                sum(fees, Decimal(0)) if fees else None,
            )
        )
    return result


def _matched(model: TradeEvent, actual: TradeEvent, max_lag_days: int = 3) -> bool:
    delay = (actual.observed - model.observed).days
    return (
        model.symbol == actual.symbol
        and model.side == actual.side
        and 0 <= delay <= max_lag_days
    )


def _pair_events_one_to_one(
    model: Sequence[TradeEvent],
    actual: Sequence[TradeEvent],
    *,
    max_lag_days: int = 3,
) -> list[tuple[TradeEvent, TradeEvent, int]]:
    """Return a maximum chronological one-to-one date/symbol/side pairing.

    Quantity and notional are intentionally not used because several retained
    model sources do not carry an account-sized order quantity.  The resulting
    coverage is therefore an event-presence diagnostic, not proof that target
    sizing was implemented.
    """

    model_groups: dict[tuple[str, str], list[TradeEvent]] = {}
    actual_groups: dict[tuple[str, str], list[TradeEvent]] = {}
    for event in model:
        model_groups.setdefault((event.symbol, event.side), []).append(event)
    for event in actual:
        actual_groups.setdefault((event.symbol, event.side), []).append(event)

    pairs: list[tuple[TradeEvent, TradeEvent, int]] = []
    for key, raw_model in sorted(model_groups.items()):
        expected = sorted(raw_model, key=lambda event: event.observed)
        observed = sorted(actual_groups.get(key, []), key=lambda event: event.observed)
        model_index = 0
        actual_index = 0
        while model_index < len(expected) and actual_index < len(observed):
            delay = (
                observed[actual_index].observed - expected[model_index].observed
            ).days
            if delay < 0:
                actual_index += 1
            elif delay > max_lag_days:
                model_index += 1
            else:
                pairs.append(
                    (
                        expected[model_index],
                        observed[actual_index],
                        delay,
                    )
                )
                model_index += 1
                actual_index += 1
    return pairs


def event_coverage(
    model: Sequence[TradeEvent], actual: Sequence[TradeEvent]
) -> dict[str, object]:
    pairs = _pair_events_one_to_one(model, actual)
    delays = [delay for _, _, delay in pairs]
    missed_count = len(model) - len(pairs)
    return {
        "actual_event_count": len(actual),
        "actual_explained_count": len(pairs),
        "actual_unexplained_count": len(actual) - len(pairs),
        "matched_delayed_count": sum(delay > 0 for delay in delays),
        "matched_same_date_count": sum(delay == 0 for delay in delays),
        "mean_calendar_day_lag": statistics.fmean(delays) if delays else None,
        "missed_model_event_count": missed_count,
        "model_event_count": len(model),
        "model_event_coverage": len(pairs) / len(model) if model else None,
        "quantity_and_notional_tested": False,
        "status": (
            "TESTED_ONE_TO_ONE_DATE_SYMBOL_SIDE_WITH_ZERO_TO_THREE_DAY_LAG_"
            "QUANTITY_NOT_TESTED"
        ),
    }


def _ibkr_actual_trades(
    catalog: Mapping[str, Any],
    xml_paths: Sequence[Path],
    *,
    accepted_as_of: date,
) -> tuple[list[TradeEvent], dict[str, object]]:
    accepted = {
        str(row.get("provider_execution_id_sha256"))
        for row in catalog.get("transactions", [])
        if isinstance(row, dict)
        and row.get("strategy_id") == "p123-ai-factor"
        and str(row.get("kind", "")).startswith("TRADE:")
    }
    if not accepted:
        raise ImplementationReconciliationError(
            "IBKR AI execution crosswalk is unavailable"
        )
    events: dict[str, TradeEvent] = {}
    seen: set[str] = set()
    raw_count = 0
    for path in xml_paths:
        for _, element in ElementTree.iterparse(path, events=("end",)):
            if element.tag.rsplit("}", 1)[-1] != "Trade":
                element.clear()
                continue
            identity = next(
                (
                    str(element.attrib.get(field) or "").strip()
                    for field in ("ibExecID", "transactionID", "tradeID")
                    if str(element.attrib.get(field) or "").strip()
                ),
                "",
            )
            if not identity:
                element.clear()
                continue
            digest = hashlib.sha256(identity.encode()).hexdigest()
            if digest not in accepted:
                element.clear()
                continue
            seen.add(digest)
            observed_text = str(
                element.attrib.get("tradeDate") or element.attrib.get("dateTime") or ""
            )[:8]
            observed = datetime.strptime(observed_text, "%Y%m%d").date()
            if observed > accepted_as_of:
                element.clear()
                continue
            raw_count += 1
            side = str(element.attrib.get("buySell") or "").upper()
            symbol = str(element.attrib.get("symbol") or "").upper().strip()
            quantity = _decimal(element.attrib.get("quantity"))
            price = _decimal(element.attrib.get("tradePrice"))
            commission = _decimal(element.attrib.get("ibCommission")) or Decimal(0)
            taxes = _decimal(element.attrib.get("taxes")) or Decimal(0)
            event = TradeEvent(
                observed,
                symbol,
                side,
                abs(quantity) if quantity is not None else None,
                price,
                abs(commission) + abs(taxes),
            )
            existing = events.get(digest)
            if existing is not None and existing != event:
                raise ImplementationReconciliationError(
                    "IBKR execution differs across retained XML sources"
                )
            events[digest] = event
            element.clear()
    missing = accepted - seen
    if missing:
        raise ImplementationReconciliationError(
            f"IBKR raw execution detail is missing for {len(missing)} accepted trades"
        )
    return _aggregate_events(events.values()), {
        "accepted_execution_rows": len(events),
        "deduplicated_raw_execution_rows": len(events),
        "overlapping_raw_rows": raw_count - len(events),
        "status": "PASS_ALL_ACCEPTED_EXECUTIONS_JOINED_TO_RAW_DETAIL",
    }


def _p123_managed_rows(
    managed: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    economic_rows: list[dict[str, Any]] = []
    for row in managed:
        economic = {
            key: value
            for key, value in row.items()
            if key not in _P123_HAR_PROVENANCE_FIELDS
        }
        if economic not in economic_rows:
            economic_rows.append(economic)
    return economic_rows


def _p123_book_ids(
    managed: Sequence[Mapping[str, Any]], registry: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, dict[str, str]], Mapping[str, Any]]:
    managed = _p123_managed_rows(managed)
    primary_rows = [
        row
        for row in managed
        if "small and micro cap index 125 stocks"
        in str(row.get("assetName") or "").casefold()
        and str(row.get("isAccountLive") or "").casefold() == "true"
    ]
    if len(primary_rows) != 1:
        raise ImplementationReconciliationError(
            "Portfolio123 primary AI connected model is not unique"
        )
    primary = primary_rows[0]

    admitted_patterns = {
        "TEMP_AI_BIG_CAPS": "ai big caps start 05/12/2025 live",
        "TEMP_COMBO_SENTIMENT": "combo ai factor + trad sent. + sent. actuals start oct 2025 live",
        "TEMP_LONG_SHORT": "ai large cap strategy book long short twm 25% live",
    }
    primary_id = str(primary.get("assetUid") or "")
    if not primary_id:
        raise ImplementationReconciliationError(
            "Portfolio123 primary AI model identity is unavailable"
        )
    result: dict[str, dict[str, str]] = {
        "PRIMARY_AI_FACTOR": {
            "connection_status": "CURRENT_CONNECTED_PRIMARY",
            "entity_id": primary_id,
            "name": str(primary.get("assetName") or "AI Factor"),
        }
    }

    primary_account = str(primary.get("account") or "")
    primary_account_uid = str(primary.get("accountUid") or "")
    current_by_id: dict[str, Mapping[str, Any]] = {}
    for row in managed:
        entity_id = str(row.get("assetUid") or "")
        if not entity_id or entity_id == primary_id:
            continue
        same_account = (
            bool(primary_account) and str(row.get("account") or "") == primary_account
        )
        same_account_uid = (
            bool(primary_account_uid)
            and str(row.get("accountUid") or "") == primary_account_uid
        )
        if (same_account or same_account_uid) and str(
            row.get("isAccountLive") or ""
        ).casefold() == "true":
            if entity_id in current_by_id and current_by_id[entity_id] != row:
                raise ImplementationReconciliationError(
                    "Portfolio123 connected model metadata differs"
                )
            current_by_id[entity_id] = row

    admitted_by_id: dict[str, tuple[str, str]] = {}
    for role, pattern in admitted_patterns.items():
        matches = [
            (
                str(row.get("entity_id") or ""),
                str(row.get("canonical_name") or ""),
            )
            for row in registry
            if pattern in str(row.get("canonical_name") or "").casefold()
            and " bt" not in str(row.get("canonical_name") or "").casefold()
        ]
        matches = sorted(set(item for item in matches if item[0]))
        if len(matches) != 1:
            raise ImplementationReconciliationError(
                f"Portfolio123 AI book is not unique: {role}"
            )
        entity_id, name = matches[0]
        admitted_by_id[entity_id] = (role, name)

    for entity_id, connected_row in sorted(
        current_by_id.items(), key=lambda item: str(item[1].get("assetName") or "")
    ):
        admitted = admitted_by_id.get(entity_id)
        role = (
            admitted[0]
            if admitted
            else (
                "TEMP_CONNECTED_"
                + re.sub(
                    r"[^A-Z0-9]+",
                    "_",
                    str(connected_row.get("assetName") or entity_id).upper(),
                ).strip("_")[:72]
            )
        )
        result[role] = {
            "connection_status": (
                "CURRENT_CONNECTED_AND_HISTORICAL_ADMITTED"
                if admitted
                else "CURRENT_CONNECTED_TEMPORARY"
            ),
            "entity_id": entity_id,
            "name": str(
                connected_row.get("assetName") or (admitted[1] if admitted else role)
            ),
        }

    for entity_id, (role, name) in admitted_by_id.items():
        if any(item["entity_id"] == entity_id for item in result.values()):
            continue
        result[role] = {
            "connection_status": "HISTORICAL_ADMITTED_NOT_CURRENTLY_CONNECTED",
            "entity_id": entity_id,
            "name": name,
        }
    return result, primary


def _p123_trade_events(
    rows: Sequence[Mapping[str, Any]],
    entity_id: str,
    *,
    accepted_as_of: date,
) -> list[TradeEvent]:
    events = []
    for row in rows:
        if str(row.get("_entity_id") or "") != entity_id:
            continue
        side = str(row.get("Type") or "").upper().strip()
        if side not in TRADE_SIDES:
            continue
        raw_date = str(row.get("Date") or "").strip()
        observed = _excel_date(raw_date, "Portfolio123 transaction date")
        if observed > accepted_as_of:
            continue
        symbol = str(row.get("Symbol") or "").upper().strip()
        quantity = _decimal(row.get("Shares"))
        price = _decimal(row.get("Price"))
        fees = _decimal(row.get("TotFees"))
        events.append(
            TradeEvent(
                observed,
                symbol,
                side,
                abs(quantity) if quantity is not None else None,
                price,
                abs(fees) if fees is not None else None,
            )
        )
    return _aggregate_events(events)


_P123_TRANSACTION_BASE_COLUMNS: Final = (
    "Date",
    "Price",
    "Shares",
    "_entity_id",
)
_P123_TRANSACTION_ALIASES: Final = {
    "Type": ("Type", "TRADE"),
    "Symbol": ("Symbol", "Ticker"),
    "TotFees": ("TotFees", "Tot Fees"),
}


def _p123_alias_value(semantic: str, value: object) -> object | None:
    if value is None or not str(value).strip():
        return None
    if semantic == "Type":
        return str(value).strip().upper()
    if semantic == "Symbol":
        return str(value).strip().upper()
    if semantic == "TotFees":
        return _decimal(value)
    return str(value).strip()


def _read_p123_transactions(path: Path) -> list[dict[str, Any]]:
    """Read one supported producer schema and bind aliases to canonical keys."""
    names = tuple(str(name) for name in parquet.read_schema(path).names)

    missing = [
        column for column in _P123_TRANSACTION_BASE_COLUMNS if column not in names
    ]
    if missing:
        raise ImplementationReconciliationError(
            f"missing required P123 transaction columns: {', '.join(missing)}"
        )
    columns = list(_P123_TRANSACTION_BASE_COLUMNS)
    for semantic, aliases in _P123_TRANSACTION_ALIASES.items():
        present = [alias for alias in aliases if alias in names]
        if not present:
            label = "/".join(aliases)
            raise ImplementationReconciliationError(
                f"missing supported P123 transaction {semantic.casefold()} column "
                f"({label})"
            )
        columns.extend(present)

    rows = parquet.read_table(path, columns=columns).to_pylist()
    normalized_rows: list[dict[str, Any]] = []
    for row in rows:
        normalized = dict(row)
        for semantic, aliases in _P123_TRANSACTION_ALIASES.items():
            populated = []
            for alias in aliases:
                if alias not in row:
                    continue
                value = _p123_alias_value(semantic, row.get(alias))
                if value is not None:
                    populated.append((alias, value))
            values = {value for _, value in populated}
            if len(values) > 1:
                raise ImplementationReconciliationError(
                    "conflicting populated P123 transaction "
                    f"{semantic.casefold()} aliases"
                )
            normalized[semantic] = populated[0][1] if populated else None
        normalized_rows.append(normalized)
    return normalized_rows


_TT_ENDPOINT_NAMES: Final = frozenset(
    {
        "holdings-history.json",
        "last-rebalance.txt",
        "last-update.txt",
        "performance-chart.json",
        "performance-table.json",
        "portfolio-holdings.json",
    }
)


# the capture roles that supply a live fallback: the JSON capture holds the live holdings, the
# text capture holds the last-rebalance marker the override compares with the row date; the
# market-vane capture feeds neither
_LIVE_FALLBACK_CAPTURE_ROLES: Final = {
    "LIVE_PORTFOLIO_HOLDINGS": ("json",),
    "LIVE_HOLDINGS_OVERRIDE": ("json", "txt"),
}


def tt_capture_bound_utc(cutoff: date) -> datetime:
    """The first instant a TuringTrader capture is no longer a record of ``cutoff``.

    TuringTrader publishes a trading day's data the next morning, so the capture for a Friday
    cutoff is taken on the weekend; live holdings do not change until the next regular session
    opens.  The bound is the next NYSE trading day after ``cutoff`` at 13:30Z (the earliest US
    open).  The same rule is in
    tools/tt_source_manifest_builder.py (a test keeps the two equal).
    """

    day = cutoff + timedelta(days=1)
    while not is_nyse_trading_day(day):
        day += timedelta(days=1)
    return datetime.combine(day, time(13, 30), tzinfo=timezone.utc)


# a post-bound override capture is accepted only this long after the bound: the marker proof
# (no rebalance after the as-of date) does not weaken with time, but the live weights are
# marked to market at the read instant and their gap to the dated row grows with it (measured
# up to 2 pp within one day); three days covers a weekend or a one-day holiday and no more
POST_BOUND_MAX_LATENESS: Final = timedelta(days=3)
_STRICT_MARKER_DAY: Final = re.compile(r"\d{4}-\d{2}-\d{2}")


def _marker_excludes_later_rebalance(
    fallback: Mapping[str, Any],
    capture_instants: Mapping[str, Sequence[datetime]],
    accepted_as_of: date,
    observed: date,
    capture_bound: datetime,
) -> str | None:
    """Label when the capture's own last-rebalance marker proves the live holdings are the as-of state.

    Only the override fallback carries a marker.  The marker is the date of the strategy's last
    rebalance.  Read on or after the flagged row's date (``observed``) and on or before
    ``accepted_as_of``, it says the last rebalance was the one that produced the flagged row or a
    later one not after the as-of date, so no rebalance happened after the as-of date up to the
    instant the marker was read.  The holdings are then the as-of book only if the marker was read
    no earlier than the holdings (a rebalance between the two reads would otherwise be invisible):
    every marker read must be at or after every holdings read.  The marker must be a string in
    strict YYYY-MM-DD.  The live weights are market weights at the holdings read, not target
    proportions; the caller records that instant and the gap to the dated row.  A capture later
    than ``POST_BOUND_MAX_LATENESS`` after the bound is not accepted: the rebalance exclusion does
    not weaken with time, the mark-to-market gap does.  Anything else (a later, earlier-than-row,
    unreadable or non-strict marker, a missing capture role, a marker read before the holdings, a
    capture too late) returns ``None`` and the strict bound applies.
    """

    if fallback.get("kind") != "LIVE_HOLDINGS_OVERRIDE":
        return None
    json_at, txt_at = capture_instants.get("json"), capture_instants.get("txt")
    if not json_at or not txt_at or min(txt_at) < max(json_at):
        return None
    if max(max(json_at), max(txt_at)) > capture_bound + POST_BOUND_MAX_LATENESS:
        return None
    sources = fallback.get("sources")
    marker = sources.get("last_rebalance_marker") if isinstance(sources, dict) else None
    if not isinstance(marker, dict):
        return None
    value = marker.get("value")
    if not isinstance(value, str) or not _STRICT_MARKER_DAY.fullmatch(value):
        return None
    try:
        marker_day = date.fromisoformat(value)
    except ValueError:
        return None
    if marker_day > accepted_as_of or marker_day < observed:
        return None
    return f"LAST_REBALANCE_MARKER_{marker_day.isoformat()}_NOT_AFTER_AS_OF"


def with_truncated_row_fallbacks(
    manifest: Mapping[str, Any], accepted_as_of: date
) -> Mapping[str, Any]:
    """Return the manifest with flagged TRUNCATED_ROW snapshots repaired.

    The builder flags a dated holdings row whose missing mass is explained by a
    dropped position and records where complete weights live.  The repair is
    applied on a copy at the consumer's cutoff, never to the retained file:

    * ``LAST_COMPLETE_ROW`` / ``NEXT_COMPLETE_ROW`` copy that row's weights; a
      next-row source dated after ``accepted_as_of`` is refused (no post-cutoff
      information in a historical calculation).
    * ``LIVE_HOLDINGS_OVERRIDE`` replaces the component's latest row by the live
      holdings when the row is dated the same day as the recorded last-rebalance
      marker (the live holdings are the post-rebalance state).
    * ``LIVE_PORTFOLIO_HOLDINGS`` only repairs the component's latest row and
      keeps the published weight of every shared symbol (it must agree with the
      live weight within the recorded explain tolerance); only symbols the row
      lacks are filled from the live holdings.

    A flag whose fallback is unusable fails closed.  Flags dated after the
    cutoff are ignored (the row is outside the calculation).

    The two ``LIVE_*`` fallbacks read the live holdings as they were when the
    source was captured, so they describe the cutoff only if the captures that
    supply them were taken before ``tt_capture_bound_utc(accepted_as_of)`` (the
    JSON capture, and for the override also the text capture holding the
    rebalance marker): one at or after that instant, or a manifest that records
    no instant for it, refuses them, because a rebalance after the next open
    would otherwise be read as the cutoff state.  The bound applied is recorded
    on each applied live fallback.  A later market-vane capture does not matter.
    One exception, for the override only: a capture at or after the bound is accepted when the
    capture's own last-rebalance marker is a strict YYYY-MM-DD string dated from the flagged row's
    date to ``accepted_as_of`` and every marker read was at or after every holdings read
    (``_marker_excludes_later_rebalance``): no rebalance can then have happened after the as-of
    date, so the live holdings are the as-of book.  The live weights are market weights at the read
    instant, not target proportions: the applied record carries ``post_bound_capture_accepted_by``,
    ``live_holdings_read_at_utc`` and the largest absolute weight gap to the dated row it replaces.
    LIMIT: a capture more than ``POST_BOUND_MAX_LATENESS`` (three days) after the bound is refused,
    because the mark-to-market gap grows with time even though the rebalance exclusion does not
    weaken.  A later, earlier-than-row, unreadable or non-strict marker, a missing role, a marker
    read before the holdings, or a capture past the limit keeps the strict refusal.
    The dated fallbacks and rows that are complete are not affected.
    """
    provenance = manifest.get("capture_provenance")
    validation = (
        provenance.get("holdings_row_validation")
        if isinstance(provenance, dict)
        else None
    )
    flags = validation.get("flags") if isinstance(validation, dict) else None
    if not flags:
        return manifest
    assert isinstance(validation, dict)
    explain = float(validation.get("explain_tolerance", 0.0))
    repaired = copy.deepcopy(dict(manifest))
    by_slug = {str(row["slug"]): row for row in repaired["selected_components"]}

    def refuse() -> ImplementationReconciliationError:
        return ImplementationReconciliationError(
            "TuringTrader truncated row has no usable fallback"
        )

    captures = provenance.get("captures") if isinstance(provenance, dict) else None
    capture_bound = tt_capture_bound_utc(accepted_as_of)
    capture_instants: dict[str, list[datetime]] = {}
    for item in captures if isinstance(captures, list) else []:
        stamp = item.get("captured_at_utc") if isinstance(item, dict) else None
        try:
            instant = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
            if instant.tzinfo is None:
                raise ValueError("capture instant has no offset")
            capture_instants.setdefault(str(item.get("role")), []).append(instant)
        except (ValueError, AttributeError):
            capture_instants = {}
            break

    def live_capture_after_cutoff() -> ImplementationReconciliationError:
        return ImplementationReconciliationError(
            "TuringTrader live holdings fallback needs every supplying capture "
            f"before {capture_bound.isoformat()} (the next open after the as-of date)"
        )

    applied: list[dict[str, Any]] = []
    for flag in flags:
        if not isinstance(flag, dict) or flag.get("flag") != "TRUNCATED_ROW":
            continue
        observed = str(flag.get("observed_date"))
        if date.fromisoformat(observed) > accepted_as_of:
            continue
        component = by_slug.get(str(flag.get("slug")))
        fallback = flag.get("fallback")
        if component is None or not isinstance(fallback, dict):
            raise refuse()
        marker_proof: str | None = None
        if fallback.get("kind") in _LIVE_FALLBACK_CAPTURE_ROLES:
            roles = _LIVE_FALLBACK_CAPTURE_ROLES[str(fallback.get("kind"))]
            instants = [
                moment for role in roles for moment in capture_instants.get(role, [])
            ]
            if (
                not all(role in capture_instants for role in roles)
                or max(instants) >= capture_bound
            ):
                marker_proof = _marker_excludes_later_rebalance(
                    fallback,
                    capture_instants,
                    accepted_as_of,
                    date.fromisoformat(observed),
                    capture_bound,
                )
                if marker_proof is None:
                    raise live_capture_after_cutoff()
        snapshots = component["dated_holdings"]["snapshots"]
        target = next(
            (s for s in snapshots if s.get("observed_date") == observed), None
        )
        if target is None:
            raise refuse()
        kind = fallback.get("kind")
        weights: dict[str, Any] | None = None
        if kind == "LIVE_HOLDINGS_OVERRIDE":
            sources = fallback.get("sources")
            marker = (
                sources.get("last_rebalance_marker")
                if isinstance(sources, dict)
                else None
            )
            live = {
                str(item["symbol"]): item["weight"]
                for item in component.get("current_holdings", [])
            }
            if (
                target is snapshots[-1]
                and isinstance(marker, dict)
                and marker.get("value") == observed
                and live
                and all(weight is not None for weight in live.values())
                and set(target["weights"]) <= set(live)
            ):
                weights = dict(live)
        elif kind == "LIVE_PORTFOLIO_HOLDINGS":
            live = {
                str(item["symbol"]): item["weight"]
                for item in component.get("current_holdings", [])
            }
            published = dict(target["weights"])
            if (
                target is snapshots[-1]
                and live
                and all(weight is not None for weight in live.values())
                and set(published) <= set(live)
                and all(
                    abs(float(live[k]) - float(published[k])) <= explain
                    for k in published
                )
            ):
                weights = {
                    **{k: v for k, v in live.items() if k not in published},
                    **published,
                }
        elif kind in {"LAST_COMPLETE_ROW", "NEXT_COMPLETE_ROW"}:
            source_date = str(fallback.get("observed_date"))
            source = next(
                (s for s in snapshots if s.get("observed_date") == source_date), None
            )
            if (
                source is not None
                and source is not target
                and date.fromisoformat(source_date) <= accepted_as_of
            ):
                weights = dict(source["weights"])
        if not weights:
            raise refuse()
        dated_weights = dict(target["weights"])
        target["weights"] = dict(sorted(weights.items()))
        applied.append(
            {
                "fallback": str(kind),
                "observed_date": observed,
                "slug": str(flag["slug"]),
                **(
                    {"capture_bound_utc": capture_bound.isoformat()}
                    if kind in _LIVE_FALLBACK_CAPTURE_ROLES
                    else {}
                ),
                **(
                    {
                        "post_bound_capture_accepted_by": marker_proof,
                        # the live weights are market weights at the capture instant, not
                        # target proportions: state when they were read and how far they sit
                        # from the dated row they replace (shared symbols only)
                        "live_holdings_read_at_utc": max(
                            capture_instants["json"]
                        ).isoformat(),
                        "max_abs_weight_drift_vs_dated_row": max(
                            (
                                abs(
                                    float(weights[symbol])
                                    - float(dated_weights[symbol])
                                )
                                for symbol in dated_weights
                                if symbol in weights
                            ),
                            default=None,
                        ),
                    }
                    if marker_proof is not None
                    else {}
                ),
            }
        )
    repaired["applied_truncated_row_fallbacks"] = applied
    return repaired


def _market_vane_class_ok(vane: Mapping[str, Any]) -> bool:
    """The current class is one of the eight, or the vendor's -1 recorded verbatim and flagged
    (the class is a disclosure field: no calculation reads it)."""

    current = vane.get("current_class_id")
    if type(current) is not int:
        return False
    if current in range(8):
        return True
    return (
        current == -1
        and vane.get("state") == "VENDOR_PUBLISHED_UNCLASSIFIED"
        and vane.get("note") == "vendor published -1, meaning not established"
    )


def _read_tt_source_manifest(
    path: Path,
    components: Sequence[str],
    component_weights: Mapping[str, Decimal] | None = None,
) -> dict[str, Any]:
    def valid_identity(value: object) -> bool:
        return (
            isinstance(value, dict)
            and isinstance(value.get("filename"), str)
            and bool(value["filename"].strip())
            and bool(re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha256") or "")))
            and isinstance(value.get("size_bytes"), int)
            and value["size_bytes"] > 0
        )

    manifest = _json(path, "TuringTrader source manifest")
    if (
        manifest.get("schema_version") != 1
        or manifest.get("producer") != "turingtrader-retained-capture-source-manifest"
        or manifest.get("verification") != "VERIFIED_RETAINED_CAPTURE_REPLAYABLE"
    ):
        raise ImplementationReconciliationError(
            "TuringTrader source manifest authority differs"
        )
    claimed_id = str(manifest.get("source_manifest_id") or "")
    unsigned = {
        key: value for key, value in manifest.items() if key != "source_manifest_id"
    }
    actual_id = hashlib.sha256(
        json.dumps(
            unsigned,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    if claimed_id != actual_id:
        raise ImplementationReconciliationError(
            "TuringTrader source manifest identity differs"
        )
    portfolio = manifest.get("portfolio")
    if (
        not isinstance(portfolio, dict)
        or portfolio.get("portfolio_id") != "tt-portfolio"
        or not str(portfolio.get("portfolio_version") or "").strip()
        or not str(portfolio.get("live_inception") or "").strip()
    ):
        raise ImplementationReconciliationError(
            "TuringTrader portfolio identity or version differs"
        )
    selected = manifest.get("selected_components")
    if not isinstance(selected, list) or any(
        not isinstance(row, dict) for row in selected
    ):
        raise ImplementationReconciliationError(
            "TuringTrader selected components differ"
        )
    slugs = [str(row.get("slug") or "") for row in selected]
    if (
        not slugs
        or len(set(slugs)) != len(slugs)
        or any(not slug for slug in slugs)
        or (components and slugs != list(components))
    ):
        raise ImplementationReconciliationError(
            "TuringTrader selected components differ"
        )
    for row in selected:
        nav = row.get("nav")
        dated = row.get("dated_holdings")
        current = row.get("current_holdings")
        performance = row.get("performance")
        endpoint_hashes = row.get("endpoint_hashes")
        if (
            not isinstance(nav, dict)
            or not str(nav.get("as_of_date") or "")
            or _decimal(nav.get("value")) is None
            or not isinstance(dated, dict)
            or not str(dated.get("observed_start") or "")
            or not str(dated.get("observed_end") or "")
            or not isinstance(dated.get("snapshots"), list)
            or not dated["snapshots"]
            or not isinstance(performance, dict)
            or not isinstance(performance.get("nav_history"), list)
            or not performance["nav_history"]
            or not isinstance(current, list)
            or not current
            or not str(row.get("last_update") or "")
            or not str(row.get("last_rebalance") or "")
            or not isinstance(endpoint_hashes, dict)
            or set(endpoint_hashes) != _TT_ENDPOINT_NAMES
            or _decimal(row.get("portfolio_weight")) is None
        ):
            raise ImplementationReconciliationError(
                "TuringTrader selected component evidence differs"
            )
        for identity in endpoint_hashes.values():
            if not valid_identity(identity):
                raise ImplementationReconciliationError(
                    "TuringTrader endpoint identity differs"
                )
    weights = {
        str(row["slug"]): _decimal(row.get("portfolio_weight")) for row in selected
    }
    if any(weight is None or weight <= 0 for weight in weights.values()) or abs(
        sum(
            (weight for weight in weights.values() if weight is not None),
            Decimal(0),
        )
        - Decimal(1)
    ) > Decimal("0.000000000001"):
        raise ImplementationReconciliationError(
            "TuringTrader selected component weights differ"
        )
    if component_weights is not None and any(
        abs(cast(Decimal, weights[slug]) - component_weights[slug])
        > Decimal("0.000000000001")
        for slug in components
    ):
        raise ImplementationReconciliationError(
            "TuringTrader selected component weights differ"
        )
    history = manifest.get("versioned_history")
    if (
        not isinstance(history, dict)
        or not str(history.get("component_nav_earliest_observed") or "")
        or not str(history.get("live_target_weights_complete_from") or "")
        or not isinstance(history.get("live_plus_backtest"), dict)
        or history["live_plus_backtest"].get("status")
        != "AVAILABLE_CURRENT_SPECIFICATION_BACKTEST"
        or history["live_plus_backtest"].get("method")
        != "DAILY_FIXED_WEIGHT_COMPONENT_RETURN_SUM"
        or history["live_plus_backtest"].get("compatibility_basis")
        != "CURRENT_SIX_COMPONENT_SLUGS_AND_PUBLISHED_EQUAL_WEIGHTS"
        or history["live_plus_backtest"].get("interpretation")
        != "CURRENT_SPECIFICATION_SIMULATION_NOT_HISTORICAL_COMPOSITION"
        or not str(history["live_plus_backtest"].get("strategy_version") or "")
        or not str(history["live_plus_backtest"].get("observed_start") or "")
        or not str(history["live_plus_backtest"].get("observed_end") or "")
    ):
        raise ImplementationReconciliationError(
            "TuringTrader versioned-history evidence differs"
        )
    vane = manifest.get("market_vane")
    if (
        not isinstance(vane, dict)
        or vane.get("class_ids") != list(range(8))
        or not _market_vane_class_ok(vane)
        or not isinstance(vane.get("signals"), dict)
        or not isinstance(vane.get("status_endpoint"), dict)
    ):
        raise ImplementationReconciliationError(
            "TuringTrader market-vane evidence differs"
        )
    price_tape = manifest.get("price_tape")
    if (
        not isinstance(price_tape, dict)
        or price_tape.get("dataset") != "history_adjusted"
        or not valid_identity(price_tape.get("artifact"))
        or not valid_identity(price_tape.get("source_run_manifest"))
        or not str(price_tape.get("source_run_id") or "")
        or not isinstance(price_tape.get("target"), dict)
        or not price_tape["target"].get("symbols")
        or not str(price_tape["target"].get("observed_start") or "")
        or not str(price_tape["target"].get("observed_end") or "")
    ):
        raise ImplementationReconciliationError(
            "TuringTrader adjusted price evidence differs"
        )
    return manifest


def _ai_reconciliation(
    p123_root: Path,
    ibkr_catalog: Mapping[str, Any],
    ibkr_xml_paths: Sequence[Path],
    ledger: Mapping[str, Any],
    *,
    accepted_as_of: date,
    provider_return_policy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    tables = p123_root / "tables"
    managed = parquet.read_table(tables / "har_managed_metadata.parquet").to_pylist()
    registry = parquet.read_table(
        tables / "strategy_registry.parquet",
        columns=["canonical_name", "entity_id"],
    ).to_pylist()
    transactions = _read_p123_transactions(tables / "har_transactions.parquet")
    book_inventory, _ = _p123_book_ids(managed, registry)
    actual, join = _ibkr_actual_trades(
        ibkr_catalog, ibkr_xml_paths, accepted_as_of=accepted_as_of
    )
    if not actual:
        raise _insufficient_exact_common_data()
    actual_start = min(row.observed for row in actual)
    actual_end = max(row.observed for row in actual)
    books = {
        role: [
            row
            for row in _p123_trade_events(
                transactions, item["entity_id"], accepted_as_of=accepted_as_of
            )
            if actual_start <= row.observed <= actual_end
        ]
        for role, item in book_inventory.items()
    }
    if not books.get("PRIMARY_AI_FACTOR"):
        raise _insufficient_exact_common_data()
    coverage = {role: event_coverage(rows, actual) for role, rows in books.items()}
    classification = {
        "AMBIGUOUS_PRIMARY_AND_TEMPORARY": 0,
        "PRIMARY_ONLY": 0,
        "TEMPORARY_ONLY": 0,
        "UNEXPLAINED": 0,
    }
    temporary_roles = [role for role in books if role != "PRIMARY_AI_FACTOR"]
    for event in actual:
        primary_match = any(
            _matched(model, event) for model in books["PRIMARY_AI_FACTOR"]
        )
        temporary_match = any(
            _matched(model, event) for role in temporary_roles for model in books[role]
        )
        if primary_match and temporary_match:
            classification["AMBIGUOUS_PRIMARY_AND_TEMPORARY"] += 1
        elif primary_match:
            classification["PRIMARY_ONLY"] += 1
        elif temporary_match:
            classification["TEMPORARY_ONLY"] += 1
        else:
            classification["UNEXPLAINED"] += 1

    provider = _returns(
        ledger.get("provider_strategy_returns", []),
        strategy_id="p123-ai-factor",
        exclude_layers=MODEL_EXCLUDED_LAYERS,
        accepted_as_of=accepted_as_of,
    )
    account = _returns(
        ledger.get("strategy_returns", []),
        strategy_id="p123-ai-factor",
        evidence_layer="ACCOUNT_LIVE",
        accepted_as_of=accepted_as_of,
    )
    account_summary: dict[str, Any] = {}
    metrics: dict[str, Any]
    return_window: dict[str, Any]
    if provider_return_policy is not None:
        if provider or len(account) < 2:
            raise ImplementationReconciliationError(
                "P123 policy disposition requires no model returns and valid actual returns"
            )
        metrics = {
            "status": UNAVAILABLE_POLICY_NOT_ADMITTED,
            "observations": 0,
            "model_cumulative_return": None,
            "account_minus_model_cumulative": None,
            "policy_evidence": dict(provider_return_policy),
        }
        return_window = {
            "status": UNAVAILABLE_POLICY_NOT_ADMITTED,
            "expanded_exact_common_gap": None,
            "expanded_minus_declared_gap": None,
            "prior_declared_overlap": None,
            "policy_evidence": dict(provider_return_policy),
        }
        account_dates = sorted(account)
        account_summary = {
            "account_live_return_summary": {
                "status": "AVAILABLE",
                "observations": len(account_dates),
                "observed_start": account_dates[0].isoformat(),
                "observed_end": account_dates[-1].isoformat(),
                "cumulative_return": _compound(account[day] for day in account_dates),
            }
        }
    else:
        metrics = relative_metrics(provider, account, accepted_as_of=accepted_as_of)
        declared_rows = [
            row
            for row in ledger.get("strategy_evidence", [])
            if isinstance(row, dict) and row.get("strategy_id") == "p123-ai-factor"
        ]
        if len(declared_rows) != 1 or not isinstance(
            declared_rows[0].get("overlap"), dict
        ):
            raise ImplementationReconciliationError(
                "Portfolio123 declared model/account overlap is unavailable"
            )
        declared_overlap = dict(declared_rows[0]["overlap"])
        declared_gap = _float(
            declared_overlap.get("account_minus_provider_cumulative"),
            "Portfolio123 declared cumulative gap",
        )
        return_window = {
            "expanded_exact_common_gap": metrics["account_minus_model_cumulative"],
            "expanded_minus_declared_gap": (
                float(metrics["account_minus_model_cumulative"]) - declared_gap
            ),
            "prior_declared_overlap": declared_overlap,
            "status": "EXPANDED_BEYOND_PRIOR_DECLARED_OVERLAP",
        }
    actual_fees = sum((row.fees or Decimal(0) for row in actual), Decimal(0))
    primary_model_fees = sum(
        (row.fees or Decimal(0) for row in books["PRIMARY_AI_FACTOR"]),
        Decimal(0),
    )
    union_coverage = event_coverage(
        [event for role, rows in books.items() for event in rows], actual
    )
    result: dict[str, Any] = {
        **account_summary,
        "broker_execution_join": join,
        "connected_account_snapshot": {
            "status": UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT,
        },
        "costs": {
            "account_commissions_and_taxes_usd": float(actual_fees),
            "primary_model_reported_fees_usd": float(primary_model_fees),
            "status": "PRE_TAX_NOT_SLEEVE_SIZE_NORMALIZED",
        },
        "evidence_layers": [
            "PROVIDER_MODEL_TRADES",
            "CONNECTED_LIVE_MODEL",
            "TEMPORARY_LIVE_MODELS",
            "BROKER_ACTUAL_TRADES",
            "ACCOUNT_LIVE_RETURNS",
        ],
        "model_book_inventory": [
            {
                "connection_status": item["connection_status"],
                "model_event_count": len(books[role]),
                "name": item["name"],
                "role": role,
            }
            for role, item in sorted(book_inventory.items())
        ],
        "return_reconciliation": metrics,
        "return_window_comparison": return_window,
        "root_causes": [
            {
                "cause": "MULTI_MODEL_ACCOUNT_CONTAMINATION",
                "evidence": (
                    "The current connected-model roster is an undated snapshot and is "
                    "not historical authority for the accepted as-of reconciliation."
                ),
                "status": UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT,
            },
            {
                "cause": "PRIMARY_MODEL_EVENTS_NOT_IMPLEMENTED_WITHIN_LAG",
                "evidence": (
                    f"{coverage['PRIMARY_AI_FACTOR']['missed_model_event_count']} "
                    "primary AI Factor events have no one-to-one broker event match "
                    "within zero to three calendar days; quantity is not tested."
                ),
                "status": (
                    "CONFIRMED_DIAGNOSTIC"
                    if coverage["PRIMARY_AI_FACTOR"]["missed_model_event_count"]
                    else "NOT_OBSERVED"
                ),
            },
            {
                "cause": "RESIDUAL_HOLDINGS_OUTSIDE_PRIMARY_MODEL",
                "evidence": (
                    "The current account and model holdings are undated snapshots and "
                    "cannot establish a historical residual-holdings difference."
                ),
                "status": UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT,
            },
            {
                "cause": "BROKER_ACTIVITY_NOT_ATTRIBUTED_TO_ADMITTED_MODEL_BOOKS",
                "evidence": (
                    f"Even after one-to-one matching against every currently connected "
                    "and historically admitted AI-account book, at least "
                    f"{union_coverage['actual_unexplained_count']} broker events remain "
                    "unexplained. Date/symbol/side matching cannot determine whether "
                    "these are sync corrections, other models, or manual trades."
                ),
                "status": (
                    "UNRESOLVED_BLOCKING"
                    if union_coverage["actual_unexplained_count"]
                    else "NOT_OBSERVED"
                ),
            },
        ],
        "rcca_completion": {
            "exact_return_gap_causally_allocated": False,
            "status": "PARTIAL_CAUSAL_FACTORS_CONFIRMED_RESIDUAL_UNALLOCATED",
        },
        "corrective_actions": [
            "Run AI Factor in a dedicated account or require a nonblank broker model tag for every execution.",
            "Capture an effective-dated connected-model roster and target-order snapshot before each rebalance.",
            "Reconcile model target quantity and notional to broker fills one-to-one; quarantine unmatched activity.",
            "Recompute a daily primary-model counterfactual including cash, borrow, commissions, taxes, and flows.",
        ],
        "strategy_id": "p123-ai-factor",
        "strategy_name": "AI Factor [P123]",
        "trade_classification": classification,
        "trade_classification_status": (
            "CANDIDATE_MEMBERSHIP_NOT_ONE_TO_ONE_AND_NOT_QUANTITY_TESTED"
        ),
        "trade_reconciliation_by_book": coverage,
        "trade_reconciliation_union": union_coverage,
        "verification": "VERIFIED",
    }
    return with_account_leg(
        result,
        ledger.get("strategy_returns", []),
        strategy_id="p123-ai-factor",
        accepted_as_of=accepted_as_of,
        model_basis="PROVIDER_LIVE_MODEL_RETURNS",
    )


def _tt_component_weights(workbook: Path) -> dict[str, Decimal]:
    rows = _xlsx_rows(workbook, "Index")
    periods: dict[int, dict[str, Decimal]] = {}
    for period in (1, 2):
        selected: dict[str, Decimal] = {}
        for row in rows[1:]:
            if _cell(row, 5) != period:
                continue
            slug = str(_cell(row, 4) or "").strip()
            weight = _decimal(_cell(row, 6))
            if not slug or weight is None or slug in selected:
                raise ImplementationReconciliationError(
                    "TT six-component definition differs"
                )
            selected[slug] = weight
        if len(selected) != 6 or abs(
            sum(selected.values(), Decimal(0)) - Decimal(1)
        ) > Decimal("0.000000000001"):
            raise ImplementationReconciliationError(
                "TT six-component definition differs"
            )
        periods[period] = selected
    if periods[1] != periods[2]:
        raise ImplementationReconciliationError(
            "TT period-one and period-two component definitions differ"
        )
    return periods[2]


def _tt_components(workbook: Path) -> list[str]:
    return list(_tt_component_weights(workbook))


def _tt_manifest_component_weights(manifest: Mapping[str, Any]) -> dict[str, Decimal]:
    """Pin the six component identities and weights from the governed source
    manifest's ``selected_components`` (slug + portfolio_weight), not from any
    workbook. The constant-mix authority is the owner statement of 2026-10-10;
    the manifest carries the weights themselves."""
    selected = manifest.get("selected_components")
    if not isinstance(selected, list) or any(
        not isinstance(row, dict) for row in selected
    ):
        raise ImplementationReconciliationError(
            "TuringTrader selected components differ"
        )
    weights: dict[str, Decimal] = {}
    for row in selected:
        slug = str(row.get("slug") or "").strip()
        weight = _decimal(row.get("portfolio_weight"))
        if not slug or weight is None or slug in weights:
            raise ImplementationReconciliationError(
                "TuringTrader selected component weights differ"
            )
        weights[slug] = weight
    # Positive weights summing to one are already enforced, always earlier,
    # by _read_tt_source_manifest (the manifest reader) on the integrated path;
    # only the exactly-six identity pin is checked here.
    if len(weights) != 6:
        raise ImplementationReconciliationError(
            "TuringTrader selected component weights differ"
        )
    return weights


def tt_manifest_component_weights(manifest: Mapping[str, Any]) -> dict[str, Decimal]:
    """The six TuringTrader components and their weights, from the governed source manifest."""

    return _tt_manifest_component_weights(manifest)


def _tt_manifest_nav_integrity(
    manifest: Mapping[str, Any], components: Sequence[str], *, accepted_as_of: date
) -> None:
    """Fail-loud internal-consistency check replacing the workbook's validation
    role: every component NAV history must be complete and monotone-dated over
    its observed window, with no gaps in the shared live calendar."""
    selected = {
        str(row["slug"]): row
        for row in manifest["selected_components"]
        if isinstance(row, dict)
    }
    calendars: dict[str, list[date]] = {}
    for component in components:
        row = selected.get(component)
        if row is None:
            raise ImplementationReconciliationError(
                "TuringTrader component NAV history differs"
            )
        observed_dates: list[date] = []
        for item in row["performance"]["nav_history"]:
            if not isinstance(item, dict):
                raise ImplementationReconciliationError(
                    "TuringTrader component NAV history differs"
                )
            try:
                observed = date.fromisoformat(str(item.get("observed_date") or ""))
            except ValueError as exc:
                raise ImplementationReconciliationError(
                    "TuringTrader component NAV history differs"
                ) from exc
            if observed <= accepted_as_of:
                observed_dates.append(observed)
        if observed_dates != sorted(observed_dates) or len(set(observed_dates)) != len(
            observed_dates
        ):
            raise ImplementationReconciliationError(
                "TuringTrader component NAV history differs"
            )
        calendars[component] = observed_dates
    # Components legitimately diverge on market-closure days (the governed
    # full-live manifests show tt-mach-3-v3 and tt-mean-kitty-v2 omitting days
    # the other four carry), so byte-identical full histories are not the
    # contract. The downstream return computation intersects the calendars;
    # the integrity gate therefore validates each component on its own
    # (monotone, duplicate-free, non-empty — done above), requires a non-empty
    # shared intersection window, and fails closed on an isolated gap: a date
    # every OTHER component carries but this one omits inside its own observed
    # span.
    common = set.intersection(*(set(calendars[c]) for c in components))
    if not common:
        raise ImplementationReconciliationError(
            "TuringTrader component NAV history differs"
        )
    observed_sets = {c: set(calendars[c]) for c in components}
    for component in components:
        component_days = observed_sets[component]
        others = set.intersection(
            *(observed_sets[c] for c in components if c != component)
        )
        span = [
            item
            for item in others
            if min(component_days) <= item <= max(component_days)
        ]
        if any(item not in component_days for item in span):
            raise ImplementationReconciliationError(
                "TuringTrader component NAV history differs"
            )


def _tt_model_returns(
    workbook: Path, components: Sequence[str], *, accepted_as_of: date
) -> dict[date, float]:
    rows = _xlsx_rows(workbook, "raw_ttdata")
    columns = {}
    for index, raw_name in enumerate(rows[0]):
        name = str(raw_name or "")
        for component in components:
            if component not in columns and f"({component})" in name:
                columns[component] = index
    if set(columns) != set(components):
        missing = sorted(set(components) - set(columns))
        raise ImplementationReconciliationError(
            f"TT component return history differs: {missing}"
        )
    previous: dict[str, Decimal] = {}
    result: dict[date, float] = {}
    for row in rows[1:]:
        if _cell(row, 0) is None:
            continue
        observed = _excel_date(_cell(row, 0), "TT return date")
        if observed > accepted_as_of:
            continue
        levels = {
            component: _decimal(_cell(row, column))
            for component, column in columns.items()
        }
        if any(value is None or value <= 0 for value in levels.values()):
            continue
        accepted = {key: value for key, value in levels.items() if value is not None}
        if set(previous) == set(accepted):
            result[observed] = float(
                sum(
                    (accepted[key] / previous[key] - Decimal(1) for key in components),
                    Decimal(0),
                )
                / Decimal(len(components))
            )
        previous = accepted
    return result


def _tt_manifest_model_returns(
    manifest: Mapping[str, Any],
    components: Sequence[str],
    *,
    accepted_as_of: date,
) -> dict[date, float]:
    selected = {
        str(row["slug"]): row
        for row in manifest["selected_components"]
        if isinstance(row, dict)
    }
    levels: dict[str, dict[date, Decimal]] = {}
    weights: dict[str, Decimal] = {}
    for component in components:
        row = selected[component]
        component_levels: dict[date, Decimal] = {}
        for item in row["performance"]["nav_history"]:
            if not isinstance(item, dict):
                raise ImplementationReconciliationError(
                    "TuringTrader component NAV history differs"
                )
            try:
                observed = date.fromisoformat(str(item.get("observed_date") or ""))
            except ValueError as exc:
                raise ImplementationReconciliationError(
                    "TuringTrader component NAV history differs"
                ) from exc
            value = _decimal(item.get("value"))
            if value is None or value <= 0 or observed in component_levels:
                raise ImplementationReconciliationError(
                    "TuringTrader component NAV history differs"
                )
            if observed <= accepted_as_of:
                component_levels[observed] = value
        levels[component] = component_levels
        weight = _decimal(row.get("portfolio_weight"))
        if weight is None:
            raise ImplementationReconciliationError(
                "TuringTrader selected component weights differ"
            )
        weights[component] = weight
    common = sorted(set.intersection(*(set(levels[item]) for item in components)))
    require_model_through_as_of(
        "tt-portfolio", common[-1] if common else None, accepted_as_of
    )
    result: dict[date, float] = {}
    previous: dict[str, Decimal] | None = None
    for observed in common:
        current = {component: levels[component][observed] for component in components}
        if previous is not None:
            result[observed] = float(
                sum(
                    weights[component]
                    * (current[component] / previous[component] - Decimal(1))
                    for component in components
                )
            )
        previous = current
    return result


def _tt_workbook_return_parity(
    workbook: Path | None,
    manifest_returns: Mapping[date, float],
    components: Sequence[str],
    *,
    accepted_as_of: date,
) -> dict[str, object]:
    """Optional independent-workbook diagnostic. The workbook is never a gate:
    when absent the derivation is self-sufficient from the governed manifest,
    and when supplied a mismatch is reported as a diagnostic row rather than a
    refusal. The reconciliation refuses only on the manifest's own internal
    failures."""
    if workbook is None:
        return {
            "maximum_absolute_daily_return_difference": None,
            "observed_end": None,
            "observed_start": None,
            "observations": 0,
            "status": "NOT_SUPPLIED_DERIVATION_SELFSUFFICIENT",
        }
    workbook_returns = _tt_model_returns(
        workbook, components, accepted_as_of=accepted_as_of
    )
    common = sorted(set(manifest_returns) & set(workbook_returns))
    # The content-addressed payload must stay RFC 8259 JSON: never serialize inf.
    maximum_difference = (
        max((abs(manifest_returns[item] - workbook_returns[item]) for item in common))
        if common
        else None
    )
    if not common or maximum_difference is None or maximum_difference > 0.0000001:
        return {
            "observations": len(common),
            "observed_end": common[-1].isoformat() if common else None,
            "observed_start": common[0].isoformat() if common else None,
            "maximum_absolute_daily_return_difference": maximum_difference,
            "status": "DIAGNOSTIC_DIRECT_SOURCE_AND_WORKBOOK_DIFFER",
        }
    return {
        "observations": len(common),
        "observed_end": common[-1].isoformat(),
        "observed_start": common[0].isoformat(),
        "maximum_absolute_daily_return_difference": maximum_difference,
        "status": "MATCHED_DIRECT_SOURCE_TO_INDEPENDENT_WORKBOOK",
    }


def _tt_allocation_events(
    source_manifest: Mapping[str, Any],
    components: Sequence[str],
    *,
    accepted_as_of: date,
) -> tuple[list[TradeEvent], dict[str, dict[str, Decimal]]]:
    snapshots: dict[tuple[str, date], dict[str, Decimal]] = {}
    source_manifest = with_truncated_row_fallbacks(source_manifest, accepted_as_of)
    selected = {
        str(row["slug"]): row
        for row in source_manifest["selected_components"]
        if isinstance(row, dict)
    }
    component_weights: dict[str, Decimal] = {}
    for component in components:
        component_weight = _decimal(selected[component].get("portfolio_weight"))
        if component_weight is None:
            raise ImplementationReconciliationError(
                "TuringTrader selected component weights differ"
            )
        component_weights[component] = component_weight
        for row in selected[component]["dated_holdings"]["snapshots"]:
            if not isinstance(row, dict) or not isinstance(row.get("weights"), dict):
                raise ImplementationReconciliationError(
                    "TT direct-source allocation history differs"
                )
            observed = date.fromisoformat(str(row.get("observed_date") or ""))
            if observed > accepted_as_of:
                continue
            normalized = {
                str(symbol).upper().strip(): _decimal(weight)
                for symbol, weight in row["weights"].items()
            }
            if any(
                not symbol or weight is None for symbol, weight in normalized.items()
            ):
                raise ImplementationReconciliationError(
                    "TT direct-source allocation history differs"
                )
            snapshots[(component, observed)] = {
                symbol: weight
                for symbol, weight in normalized.items()
                if weight is not None
            }
    by_date: dict[date, list[tuple[str, dict[str, Decimal]]]] = {}
    for (component, observed), allocation in snapshots.items():
        by_date.setdefault(observed, []).append((component, allocation))
    state: dict[str, dict[str, Decimal]] = {}
    previous: dict[str, Decimal] | None = None
    events: list[TradeEvent] = []
    latest: dict[str, dict[str, Decimal]] = {}
    live_inception = date.fromisoformat(
        str(source_manifest["portfolio"]["live_inception"])
    )
    for observed in sorted(by_date):
        for component, allocation in by_date[observed]:
            state[component] = allocation
            latest[component] = allocation
        if set(state) != set(components):
            continue
        composite: dict[str, Decimal] = {}
        for component in components:
            for symbol, weight in state[component].items():
                composite[symbol] = (
                    composite.get(symbol, Decimal(0))
                    + weight * component_weights[component]
                )
        if previous is not None and observed >= live_inception:
            for symbol in sorted(set(previous) | set(composite)):
                delta = composite.get(symbol, Decimal(0)) - previous.get(
                    symbol, Decimal(0)
                )
                if abs(delta) < Decimal("0.0005") or symbol == "BIL":
                    continue
                events.append(
                    TradeEvent(
                        observed,
                        symbol,
                        "BUY" if delta > 0 else "SELL",
                    )
                )
        previous = composite
    return _aggregate_events(events), latest


def _mapped_transaction_rows(
    ledger: Mapping[str, Any],
    provider: Mapping[str, Any],
    *,
    strategy_id: str,
    accepted_as_of: date,
) -> list[tuple[Mapping[str, Any], date]]:
    mapped_accounts: dict[str, str] = {}
    for row in ledger.get("transactions", []):
        if not isinstance(row, dict) or row.get("strategy_id") != strategy_id:
            continue
        record_id = str(row.get("source_record_id") or "").removeprefix("schwab:")
        account_id = str(row.get("account_id") or "")
        if not record_id or not account_id:
            continue
        prior = mapped_accounts.get(record_id)
        if prior is not None and prior != account_id:
            raise ImplementationReconciliationError(
                f"mapped transaction account conflicts: {strategy_id}"
            )
        mapped_accounts[record_id] = account_id

    result: list[tuple[Mapping[str, Any], date]] = []
    for row in provider.get("transactions", []):
        if not isinstance(row, dict):
            continue
        record_id = str(row.get("record_id") or "")
        mapped_account = mapped_accounts.get(record_id)
        if mapped_account is None:
            continue
        observed = date.fromisoformat(str(row.get("event_date") or ""))
        if observed > accepted_as_of:
            continue
        if str(row.get("account_id") or "") != mapped_account:
            raise ImplementationReconciliationError(
                f"mapped transaction account differs: {strategy_id}"
            )
        result.append((row, observed))
    return result


def _tt_actual_events(
    ledger: Mapping[str, Any],
    schwab: Mapping[str, Any],
    *,
    accepted_as_of: date,
) -> list[TradeEvent]:
    events = []
    for row, observed in _mapped_transaction_rows(
        ledger,
        schwab,
        strategy_id="tt-portfolio",
        accepted_as_of=accepted_as_of,
    ):
        side = str(row.get("kind") or "").upper()
        if side not in TRADE_SIDES:
            continue
        quantity = _decimal(row.get("quantity"))
        events.append(
            TradeEvent(
                observed,
                str(row.get("symbol") or "").upper().strip(),
                side,
                abs(quantity) if quantity is not None else None,
                _decimal(row.get("execution_price")),
                abs(_decimal(row.get("fees_and_commission")) or Decimal(0)),
            )
        )
    if not events:
        raise _insufficient_exact_common_data()
    return _aggregate_events(events)


def _tt_current_weights(
    workbook: Path | None,
    components: Sequence[str],
    ledger: Mapping[str, Any],
    schwab: Mapping[str, Any],
    *,
    accepted_as_of: date,
) -> dict[str, object]:
    del workbook, components, ledger, schwab, accepted_as_of
    return {
        "status": UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT,
    }


def _on_model_dates(
    account: Mapping[date, float], model: Mapping[date, float]
) -> dict[date, float]:
    """Carry an account return booked on a day the model has none into the next
    date both series hold, so exact-common-date figures still compound it."""

    aligned: dict[date, float] = {}
    carried: list[float] = []
    for observed in sorted(account):
        # Nothing before the first shared date belongs to the window.
        if observed not in model and not aligned:
            continue
        carried.append(account[observed])
        if observed in model:
            aligned[observed] = _compound(carried) if len(carried) > 1 else carried[0]
            carried = []
    return aligned


def _tt_reconciliation(
    workbook: Path | None,
    source_manifest_path: Path,
    ledger: Mapping[str, Any],
    schwab: Mapping[str, Any],
    *,
    accepted_as_of: date,
) -> dict[str, object]:
    # Components and weights are pinned by the governed source manifest, not by
    # any workbook vintage (owner ruling 2026-10-10: the mix has not changed
    # since inception). Validate the manifest once and derive the slug order
    # from the validated payload.
    source_manifest = _read_tt_source_manifest(source_manifest_path, ())
    component_weights = _tt_manifest_component_weights(source_manifest)
    components = list(component_weights)
    _tt_manifest_nav_integrity(
        source_manifest, components, accepted_as_of=accepted_as_of
    )
    model_returns = _tt_manifest_model_returns(
        source_manifest, components, accepted_as_of=accepted_as_of
    )
    workbook_parity = _tt_workbook_return_parity(
        workbook,
        model_returns,
        components,
        accepted_as_of=accepted_as_of,
    )
    account_returns = _returns(
        ledger.get("strategy_returns", []),
        strategy_id="tt-portfolio",
        evidence_layer="ACCOUNT_LIVE",
        accepted_as_of=accepted_as_of,
    )
    account_returns = _on_model_dates(account_returns, model_returns)
    model_events, _ = _tt_allocation_events(
        source_manifest, components, accepted_as_of=accepted_as_of
    )
    actual_events = _tt_actual_events(ledger, schwab, accepted_as_of=accepted_as_of)
    common_dates = sorted(set(model_returns) & set(account_returns))
    if len(common_dates) < 2 or not model_events or not actual_events:
        raise _insufficient_exact_common_data()
    start = max(min(model_returns), min(row.observed for row in model_events))
    end = min(max(model_returns), max(account_returns))
    comparable_model = [row for row in model_events if start <= row.observed <= end]
    comparable_actual = [row for row in actual_events if start <= row.observed <= end]
    if not comparable_model or not comparable_actual:
        raise _insufficient_exact_common_data()
    fees = sum((row.fees or Decimal(0) for row in comparable_actual), Decimal(0))
    component_counts = sorted(
        {
            int(row["component_account_count"])
            for row in ledger.get("strategy_returns", [])
            if isinstance(row, dict)
            and row.get("strategy_id") == "tt-portfolio"
            and isinstance(row.get("component_account_count"), int)
            and date.fromisoformat(str(row.get("date") or "")) <= accepted_as_of
        }
    )
    historical_accounts = {
        str(row.get("account_id"))
        for row, _ in _mapped_transaction_rows(
            ledger,
            schwab,
            strategy_id="tt-portfolio",
            accepted_as_of=accepted_as_of,
        )
    }
    component_count_changed = len(component_counts) > 1
    coverage = event_coverage(comparable_model, comparable_actual)

    def segment(first: date, last: date, *, accepted_as_of: date) -> dict[str, object]:
        observed = [
            item
            for item in common_dates
            if first <= item <= last and item <= accepted_as_of
        ]
        if not observed:
            raise _insufficient_exact_common_data()
        model_value = _compound([model_returns[item] for item in observed])
        account_value = _compound([account_returns[item] for item in observed])
        return {
            "account_cumulative_return": account_value,
            "account_minus_model_cumulative": account_value - model_value,
            "model_cumulative_return": model_value,
            "observations": len(observed),
            "observed_end": observed[-1].isoformat(),
            "observed_start": observed[0].isoformat(),
        }

    first_allocation_date = min(row.observed for row in comparable_model)
    if common_dates[0] < first_allocation_date:
        before_allocation = segment(
            common_dates[0],
            first_allocation_date - timedelta(days=1),
            accepted_as_of=accepted_as_of,
        )
    else:
        before_allocation = {
            "observations": 0,
            "status": "NOT_APPLICABLE_COMPLETE_TARGET_HISTORY_FROM_LIVE_INCEPTION",
        }
    after_allocation = segment(
        first_allocation_date, common_dates[-1], accepted_as_of=accepted_as_of
    )
    concentrated_gap = segment(
        date(2026, 3, 31),
        date(2026, 4, 1),
        accepted_as_of=accepted_as_of,
    )
    result: dict[str, Any] = {
        "account_composition": {
            "component_account_counts_observed": component_counts,
            "current_position_snapshot": {
                "status": UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT,
            },
            "historical_transaction_account_count": len(historical_accounts),
            "status": (
                "CHANGED_DURING_LIVE_PERIOD"
                if component_count_changed
                else "CURRENT_BOUNDARY_UNAVAILABLE_UNDATED_SNAPSHOT"
            ),
        },
        "costs": {
            "account_fees_and_commissions_usd": float(fees),
            "after_tax_status": "UNAVAILABLE",
            "status": "PRE_TAX_OBSERVED_EXECUTION_COSTS_ONLY",
        },
        "current_target_reconciliation": _tt_current_weights(
            workbook,
            components,
            ledger,
            schwab,
            accepted_as_of=accepted_as_of,
        ),
        "evidence_layers": [
            "GOVERNED_DIRECT_SOURCE_MANIFEST",
            "CURRENT_SIX_COMPONENT_MODEL_HISTORY",
            "MODEL_ALLOCATION_CHANGES",
            "BROKER_ACTUAL_TRADES",
            "ACCOUNT_LIVE_RETURNS",
        ],
        "model_source": {
            "portfolio": source_manifest["portfolio"],
            "source_manifest_id": source_manifest["source_manifest_id"],
        },
        "component_weight_authority": TT_COMPONENT_WEIGHT_AUTHORITY,
        "component_weights": {
            component: str(component_weights[component]) for component in components
        },
        "workbook_parity": workbook_parity,
        "return_reconciliation": relative_metrics(
            model_returns, account_returns, accepted_as_of=accepted_as_of
        ),
        "return_window_decomposition": {
            "before_complete_allocation_history": before_allocation,
            "from_complete_allocation_history": after_allocation,
            "march_31_and_april_1": concentrated_gap,
            "status": "TESTED_EXACT_COMMON_DATES",
        },
        "root_causes": [
            {
                "cause": "EFFECTIVE_DATED_ACCOUNT_AND_MODEL_MEMBERSHIP_UNAVAILABLE",
                "evidence": (
                    f"{len(historical_accounts)} accounts appear in bounded mapped "
                    "transactions. The undated current position perimeter is not "
                    "historical authority, so no current numeric comparison is emitted."
                ),
                "status": UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT,
            },
            {
                "cause": "MODEL_EVENT_IMPLEMENTATION_GAPS",
                "evidence": (
                    f"{coverage['missed_model_event_count']} model allocation events "
                    "lack a same-symbol, same-direction broker event within three days."
                ),
                "status": (
                    "CONFIRMED_DIAGNOSTIC"
                    if coverage["missed_model_event_count"]
                    else "NOT_OBSERVED"
                ),
            },
            {
                "cause": "CASH_PROXY_AND_POSITION_SIZING_DIFFERENCES",
                "evidence": (
                    "The current workbook targets and Schwab positions are undated "
                    "snapshots and are not historical authority for a measured weight gap."
                ),
                "status": UNAVAILABLE_UNDATED_CURRENT_SNAPSHOT,
            },
            {
                "cause": "MARCH_31_APRIL_1_CAPTURE_BREAK",
                "evidence": (
                    "The two exact-common dates account for "
                    f"{concentrated_gap['account_minus_model_cumulative']:.6f} of "
                    "account-minus-model cumulative return; the model retained material "
                    "SPY and UMDD exposure while the mapped accounts sold those symbols."
                ),
                "status": "CONFIRMED",
            },
        ],
        "rcca_completion": {
            "exact_return_gap_causally_allocated": False,
            "status": "PARTIAL_EVENT_CAUSES_CONFIRMED_MEMBERSHIP_CAUSE_UNRESOLVED",
        },
        "corrective_actions": [
            "Persist the effective-dated TT component roster and version used by each live account.",
            "Capture composite target weights and account-sized orders at every rebalance before broker submission.",
            "Reconcile each target order to fills by account, symbol, side, quantity, notional, and timestamp.",
            "Treat BIL and cash consistently while retaining both strict and economic-distance controls.",
        ],
        "strategy_id": "tt-portfolio",
        "strategy_name": "TT Portfolio",
        "trade_reconciliation": coverage,
        "verification": "VERIFIED",
    }
    return with_account_leg(
        result,
        ledger.get("strategy_returns", []),
        strategy_id="tt-portfolio",
        accepted_as_of=accepted_as_of,
        model_basis="TT_SOURCE_MANIFEST_MODEL_RETURNS",
    )


def _market_prices(path: Path, *, accepted_as_of: date) -> dict[date, float]:
    payload = _json(path, "SPXL market-data artifact")
    if (
        payload.get("provider") != "yahoo"
        or payload.get("transport") != "yfinance"
        or payload.get("dataset") != "history"
    ):
        raise ImplementationReconciliationError("SPXL market-data authority differs")
    result = {}
    source_observations = 0
    for row in payload.get("rows", []):
        if not isinstance(row, dict) or row.get("Ticker") != "SPXL":
            continue
        source_observations += 1
        observed = datetime.fromisoformat(str(row.get("Date"))).date()
        if observed > accepted_as_of:
            continue
        value = row.get("Adj Close") or row.get("Close")
        result[observed] = _float(value, "SPXL adjusted close")
    if source_observations < 100:
        raise ImplementationReconciliationError("SPXL market history is insufficient")
    if len(result) < 2:
        raise _insufficient_exact_common_data()
    return result


def _next_trading_day(
    observed: date, calendar: Sequence[date], *, accepted_as_of: date
) -> date:
    matches = [item for item in calendar if observed <= item <= accepted_as_of]
    if not matches:
        raise _insufficient_exact_common_data()
    return matches[0]


def _grizzly_model_states(
    signal_path: Path, calendar: Sequence[date], *, accepted_as_of: date
) -> tuple[dict[date, bool], list[TradeEvent]]:
    try:
        with signal_path.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.DictReader(handle))
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise ImplementationReconciliationError(
            "Grizzly signal file is invalid"
        ) from exc
    signals: list[tuple[datetime, str]] = []
    for row in rows:
        raw_timestamp = str(
            row.get("Date (New York time)") or row.get("Date (ET)") or ""
        ).strip()
        if raw_timestamp.endswith(" ET"):
            raw_timestamp = raw_timestamp[:-3]
        parsed_observed: datetime | None = None
        for pattern in (
            "%m/%d/%Y, %I:%M %p",
            "%m/%d/%Y %I:%M %p",
            "%Y-%m-%d %H:%M",
        ):
            try:
                parsed_observed = datetime.strptime(raw_timestamp, pattern)
                break
            except ValueError:
                continue
        if parsed_observed is None:
            raise ImplementationReconciliationError(
                "Grizzly signal timestamp is invalid"
            )
        if parsed_observed.date() > accepted_as_of:
            continue
        action = str(row.get("Trade") or row.get("Action") or "").casefold()
        if action not in {"sell", "rebuy", "buy"}:
            continue
        signals.append((parsed_observed, action))
    signals.sort()
    calendar = sorted(item for item in calendar if item <= accepted_as_of)
    if len(calendar) < 2:
        raise _insufficient_exact_common_data()
    require_model_through_as_of("grizzlybears-vtma", calendar[-1], accepted_as_of)
    first = calendar[0]
    invested = False
    for observed, action in signals:
        if observed.date() >= first:
            break
        invested = action != "sell"
    effective: dict[date, list[tuple[datetime, str]]] = {}
    for observed, action in signals:
        raw_day = observed.date() + (
            timedelta(days=1) if observed.hour >= 16 else timedelta(0)
        )
        if raw_day > calendar[-1]:
            continue
        trade_day = _next_trading_day(raw_day, calendar, accepted_as_of=accepted_as_of)
        effective.setdefault(trade_day, []).append((observed, action))
    states: dict[date, bool] = {}
    events: list[TradeEvent] = []
    for trading_day in calendar:
        before = invested
        for _, action in sorted(effective.get(trading_day, [])):
            invested = action != "sell"
        if invested != before:
            events.append(
                TradeEvent(trading_day, "SPXL", "BUY" if invested else "SELL")
            )
        states[trading_day] = invested
    return states, events


def _grizzly_actual(
    ledger: Mapping[str, Any],
    schwab: Mapping[str, Any],
    *,
    accepted_as_of: date,
) -> tuple[dict[date, bool], list[TradeEvent]]:
    mapped_rows = _mapped_transaction_rows(
        ledger,
        schwab,
        strategy_id="grizzlybears-vtma",
        accepted_as_of=accepted_as_of,
    )
    accounts = {str(row.get("account_id") or "") for row, _ in mapped_rows}
    if len(accounts) != 1:
        raise _insufficient_exact_common_data()
    account = next(iter(accounts))
    events = []
    for row, observed in mapped_rows:
        if str(row.get("account_id")) != account:
            continue
        if str(row.get("symbol") or "").upper() != "SPXL":
            continue
        side = str(row.get("kind") or "").upper()
        if side not in TRADE_SIDES:
            continue
        quantity = _decimal(row.get("quantity"))
        events.append(
            TradeEvent(
                observed,
                "SPXL",
                side,
                abs(quantity) if quantity is not None else None,
                _decimal(row.get("execution_price")),
                abs(_decimal(row.get("fees_and_commission")) or Decimal(0)),
            )
        )
    aggregated = _aggregate_events(events)
    if not aggregated:
        raise _insufficient_exact_common_data()
    states: dict[date, bool] = {}
    invested = False
    for event in aggregated:
        invested = event.side == "BUY"
        states[event.observed] = invested
    return states, aggregated


def _expand_actual_states(
    events: Sequence[TradeEvent],
    calendar: Sequence[date],
    *,
    accepted_as_of: date,
) -> dict[date, bool]:
    by_date: dict[date, list[TradeEvent]] = {}
    for event in events:
        if event.observed > accepted_as_of:
            continue
        by_date.setdefault(event.observed, []).append(event)
    position = Decimal(0)
    result = {}
    for observed in sorted(item for item in calendar if item <= accepted_as_of):
        for event in by_date.get(observed, []):
            if event.quantity is None:
                raise ImplementationReconciliationError(
                    "Grizzly broker quantity is required for end-of-day state"
                )
            position += event.quantity * (
                Decimal(1) if event.side == "BUY" else Decimal(-1)
            )
        if position < 0:
            raise ImplementationReconciliationError(
                "Grizzly reconstructed SPXL position is negative"
            )
        result[observed] = position > 0
    return result


def _state_returns(
    prices: Mapping[date, float],
    states: Mapping[date, bool],
    *,
    accepted_as_of: date,
) -> dict[date, float]:
    result = {}
    previous_day = None
    previous_price = None
    for observed in sorted(prices):
        if observed > accepted_as_of:
            continue
        if previous_day is not None and previous_price is not None:
            result[observed] = (
                prices[observed] / previous_price - 1.0
                if states.get(previous_day, False)
                else 0.0
            )
        previous_day = observed
        previous_price = prices[observed]
    return result


def _grizzly_reconciliation(
    signals: Path,
    market_data: Path,
    ledger: Mapping[str, Any],
    schwab: Mapping[str, Any],
    *,
    accepted_as_of: date,
) -> dict[str, object]:
    prices = _market_prices(market_data, accepted_as_of=accepted_as_of)
    calendar = sorted(prices)
    model_states, model_events = _grizzly_model_states(
        signals, calendar, accepted_as_of=accepted_as_of
    )
    _, actual_events = _grizzly_actual(ledger, schwab, accepted_as_of=accepted_as_of)
    actual_states = _expand_actual_states(
        actual_events, calendar, accepted_as_of=accepted_as_of
    )
    start = max(calendar[0], min(row.observed for row in actual_events))
    end = min(calendar[-1], max(row.observed for row in actual_events))
    comparable_calendar = [item for item in calendar if start <= item <= end]
    if len(comparable_calendar) < 2:
        raise _insufficient_exact_common_data()
    comparable_model_events = [
        event for event in model_events if start <= event.observed <= end
    ]
    comparable_actual_events = [
        event for event in actual_events if start <= event.observed <= end
    ]
    if not comparable_model_events or not comparable_actual_events:
        raise _insufficient_exact_common_data()
    mismatches = [
        observed
        for observed in comparable_calendar
        if model_states[observed] != actual_states[observed]
    ]
    model_proxy = _state_returns(prices, model_states, accepted_as_of=accepted_as_of)
    actual_state_proxy = _state_returns(
        prices, actual_states, accepted_as_of=accepted_as_of
    )
    account_returns = _returns(
        ledger.get("strategy_returns", []),
        strategy_id="grizzlybears-vtma",
        evidence_layer="ACCOUNT_LIVE",
        accepted_as_of=accepted_as_of,
    )
    fees = sum((event.fees or Decimal(0) for event in actual_events), Decimal(0))
    coverage = event_coverage(
        comparable_model_events,
        comparable_actual_events,
    )
    bounded_pairs = _pair_events_one_to_one(
        comparable_model_events,
        comparable_actual_events,
    )
    delayed_rebuys = [
        (model, actual, delay)
        for model, actual, delay in bounded_pairs
        if model.side == "BUY" and delay > 0
    ]
    missed_model_rebuys = max(
        0,
        sum(event.side == "BUY" for event in comparable_model_events)
        - sum(model.side == "BUY" for model, _, _ in bounded_pairs),
    )
    march_13 = [
        event
        for event in actual_events
        if event.observed == date(2026, 3, 13) and event.side == "SELL"
    ]
    common = sorted(set(model_proxy) & set(actual_state_proxy) & set(account_returns))
    if len(common) < 2:
        raise _insufficient_exact_common_data()
    model_common = _compound([model_proxy[item] for item in common])
    state_common = _compound([actual_state_proxy[item] for item in common])
    account_common = _compound([account_returns[item] for item in common])
    result: dict[str, Any] = {
        "costs": {
            "account_fees_and_commissions_usd": float(fees),
            "status": "PRE_TAX_OBSERVED_EXECUTION_COSTS_ONLY",
        },
        "evidence_layers": [
            "SUBSCRIBER_MODEL_SIGNALS",
            "BROKER_ACTUAL_TRADES",
            "ACCOUNT_LIVE_RETURNS",
            "PUBLIC_SPXL_PRICE_PROXY",
        ],
        "holding_state_reconciliation": {
            "account_cash_model_invested_days": sum(
                model_states[day] and not actual_states[day] for day in mismatches
            ),
            "account_invested_model_cash_days": sum(
                actual_states[day] and not model_states[day] for day in mismatches
            ),
            "mismatched_trading_days": len(mismatches),
            "observed_end": end.isoformat(),
            "observed_start": start.isoformat(),
            "status": "TESTED_SIGNED_QUANTITY_END_OF_DAY_HOLDING_STATE",
        },
        "implementation_return_bridge": {
            "account_minus_actual_state_close_proxy": account_common - state_common,
            "account_return": account_common,
            "actual_state_close_proxy_minus_model_close_proxy": (
                state_common - model_common
            ),
            "actual_state_close_proxy_return": state_common,
            "model_close_proxy_return": model_common,
            "observations": len(common),
            "status": (
                "DIAGNOSTIC_STATE_AND_EXECUTION_BRIDGE_NOT_OFFICIAL_PROVIDER_NAV"
            ),
        },
        "return_reconciliation": {
            **relative_metrics(
                model_proxy, account_returns, accepted_as_of=accepted_as_of
            ),
            "model_authority": "DIAGNOSTIC_SIGNAL_STATE_TIMES_SPXL_ADJUSTED_CLOSE",
            "status": "DIAGNOSTIC_PROXY_NOT_OFFICIAL_PROVIDER_NAV",
        },
        "root_causes": [
            {
                "cause": "DELAYED_SELL_EXECUTED_AFTER_REBUY_SIGNAL",
                "evidence": (
                    "The bounded mapped execution set contains the March 13 delayed "
                    "sell after the model rebuy signal."
                    if march_13
                    else "No such delayed sell is present in bounded mapped evidence."
                ),
                "status": "CONFIRMED" if march_13 else "NOT_OBSERVED",
            },
            {
                "cause": "MISSED_REBUY_AND_SUBSEQUENT_SIGNAL_SEQUENCE",
                "evidence": (
                    f"{missed_model_rebuys} bounded model rebuy events lack a mapped "
                    "account execution within the declared lag."
                ),
                "status": "CONFIRMED" if missed_model_rebuys else "NOT_OBSERVED",
            },
            {
                "cause": "FINAL_REBUY_DELAYED",
                "evidence": (
                    f"{len(delayed_rebuys)} bounded model rebuy events have a delayed "
                    "mapped account execution."
                ),
                "status": "CONFIRMED" if delayed_rebuys else "NOT_OBSERVED",
            },
            {
                "cause": "EXECUTION_PRICE_TIMING_SIZING_AND_CASH_RESIDUAL",
                "evidence": (
                    "The signed-quantity account-state close proxy still differs from "
                    "the account return. This residual combines fill timing versus "
                    "daily adjusted close, position sizing, and cash; it is quantified "
                    "but not separated into those sub-causes."
                ),
                "status": "QUANTIFIED_COMPOSITE_NOT_FULLY_DECOMPOSED",
            },
        ],
        "rcca_completion": {
            "exact_return_gap_causally_allocated": False,
            "status": "PARTIAL_CAUSAL_BRIDGE_WITH_COMPOSITE_EXECUTION_RESIDUAL",
        },
        "corrective_actions": [
            "Acknowledge every Grizzly signal and fail closed when the broker holding state disagrees.",
            "Record account-sized target quantity, order time, fill time, and fill price for each state change.",
            "Separate signal-state timing, fill slippage, residual cash, and integer-share sizing in the rollforward.",
            "Retain SPXL as the governed implementation while labeling the futures design history separately.",
        ],
        "strategy_id": "grizzlybears-vtma",
        "strategy_name": "GrizzlyBears VTMA",
        "trade_reconciliation": coverage,
        "verification": "VERIFIED",
    }
    return with_account_leg(
        result,
        ledger.get("strategy_returns", []),
        strategy_id="grizzlybears-vtma",
        accepted_as_of=accepted_as_of,
        model_basis="SIGNAL_STATE_TIMES_SPXL_ADJUSTED_CLOSE_PROXY",
    )


def build_reconciliation(
    *,
    p123_generation_root: Path,
    ibkr_generation_root: Path,
    ibkr_xml_root: Path,
    ibkr_current_xml: Path,
    schwab_catalog_path: Path,
    provider_ledger_root: Path,
    tt_workbook: Path | None,
    tt_source_manifest: Path,
    grizzly_signals: Path,
    grizzly_blended_history: Path | None = None,
    spxl_market_data: Path,
    as_of_date: str,
) -> bytes:
    accepted_as_of = date.fromisoformat(as_of_date)
    ledger_manifest = _json(
        provider_ledger_root / "generation.json", "provider-ledger manifest"
    )
    if ledger_manifest.get("verification") != "VERIFIED":
        raise ImplementationReconciliationError("provider ledger is not verified")
    ledger_path = provider_ledger_root / "provider-ledger.json"
    sources = [
        _verify_artifact(
            ledger_path,
            ledger_manifest,
            "normalized/provider-ledger.json",
        ),
        _verify_artifact(
            schwab_catalog_path,
            ledger_manifest,
            "providers/schwab/schwab-generation.json",
        ),
    ]
    ledger = _json(ledger_path, "provider ledger")
    schwab = _json(schwab_catalog_path, "Schwab catalog")
    provider_return_policy = p123_provider_return_policy(
        provider_ledger_root, accepted_as_of=accepted_as_of
    )
    if provider_return_policy is not None:
        sources.extend(
            [
                _source(
                    provider_ledger_root / "generation.json", "provider-ledger-manifest"
                ),
                _verify_artifact(
                    provider_ledger_root / "admit-or-declare-receipt.json",
                    ledger_manifest,
                    "normalized/admit-or-declare-receipt.json",
                ),
            ]
        )

    p123_manifest_path = p123_generation_root / "generation.json"
    p123_manifest = _json(p123_manifest_path, "Portfolio123 generation manifest")
    if p123_manifest.get("verification") != "VERIFIED":
        raise ImplementationReconciliationError(
            "Portfolio123 generation is not verified"
        )
    sources.append(
        _verify_artifact(
            p123_manifest_path,
            ledger_manifest,
            "providers/portfolio123/generation.json",
        )
    )
    for artifact_id in (
        "tables/har_managed_metadata.parquet",
        "tables/har_transactions.parquet",
        "tables/strategy_registry.parquet",
    ):
        sources.append(
            _verify_artifact(
                p123_generation_root / artifact_id,
                p123_manifest,
                artifact_id,
            )
        )

    ibkr_manifest = _json(
        ibkr_generation_root / "generation.json", "IBKR generation manifest"
    )
    if ibkr_manifest.get("verification") != "VERIFIED":
        raise ImplementationReconciliationError("IBKR generation is not verified")
    ibkr_catalog_path = ibkr_generation_root / "ibkr-catalog.json"
    sources.append(
        _verify_artifact(
            ibkr_catalog_path,
            ledger_manifest,
            "providers/ibkr/ibkr-catalog.json",
        )
    )
    ibkr_catalog = _json(ibkr_catalog_path, "IBKR catalog")
    xml_paths = sorted(ibkr_xml_root.glob("AllAccounts_Accounting_XML_*.xml"))
    xml_paths = [path for path in xml_paths if "observed_schema" not in path.name]
    xml_paths.append(ibkr_current_xml)
    manifest_xml = {
        (str(item.get("sha256")), item.get("size_bytes")): item
        for item in ibkr_manifest.get("artifacts", [])
        if isinstance(item, dict)
        and str(item.get("artifact_id", "")).endswith(".xml")
        and "activity-flex" in str(item.get("schema", {}).get("name", ""))
    }
    for path in xml_paths:
        identity = _sha256(path)
        if identity not in manifest_xml:
            raise ImplementationReconciliationError(
                f"IBKR XML is outside the verified generation: {path.name}"
            )
        sources.append(
            {
                "artifact_id": "ibkr/raw-activity-flex",
                "filename": path.name,
                "sha256": identity[0],
                "size_bytes": identity[1],
            }
        )
    if tt_workbook is not None:
        sources.append(_source(tt_workbook, "turingtrader-current-api-workbook"))
    sources.extend(
        [
            _source(tt_source_manifest, "turingtrader-source-manifest"),
            _source(
                grizzly_signals,
                (
                    "grizzlybulls-live-only-trade-history"
                    if grizzly_blended_history is not None
                    else "grizzlybulls-subscriber-live-signals"
                ),
            ),
            _source(spxl_market_data, "yahoo-finance-spxl-history"),
        ]
    )
    grizzly_history_validation = None
    if grizzly_blended_history is not None:
        _, grizzly_history_validation, _ = _grizzly_manual_histories(
            grizzly_blended_history,
            grizzly_signals,
            accepted_as_of=accepted_as_of,
        )
        sources.append(
            _source(
                grizzly_blended_history,
                "grizzlybulls-all-backtest-live-trade-history",
            )
        )

    grizzly = _grizzly_reconciliation(
        grizzly_signals,
        spxl_market_data,
        ledger,
        schwab,
        accepted_as_of=accepted_as_of,
    )
    if grizzly_history_validation is not None:
        grizzly["signal_history_validation"] = grizzly_history_validation
    strategies = [
        _ai_reconciliation(
            p123_generation_root,
            ibkr_catalog,
            xml_paths,
            ledger,
            accepted_as_of=accepted_as_of,
            provider_return_policy=provider_return_policy,
        ),
        grizzly,
        _tt_reconciliation(
            tt_workbook,
            tt_source_manifest,
            ledger,
            schwab,
            accepted_as_of=accepted_as_of,
        ),
    ]
    payload: dict[str, object] = {
        "as_of_date": accepted_as_of.isoformat(),
        "builder": "portfolio-implementation-reconciliation",
        "builder_version": BUILDER_VERSION,
        "evidence_boundary": (
            "Model/provider instructions, connected live books, broker executions, "
            "and account returns remain separately identified; no holding-based "
            "strategy inference is used."
        ),
        "schema_version": SCHEMA_VERSION,
        "source_artifacts": sources,
        "strategies": strategies,
        "verification": "VERIFIED",
    }
    payload["reconciliation_id"] = hashlib.sha256(
        canonical_json_bytes(payload)
    ).hexdigest()
    return canonical_json_bytes(payload)


def _write_exact(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_symlink() or path.read_bytes() != content:
            raise ImplementationReconciliationError(f"existing output differs: {path}")
        return
    with path.open("xb") as handle:
        handle.write(content)


def observed_end_table(
    strategies: Iterable[Mapping[str, Any]], as_of: date
) -> list[dict[str, Any]]:
    """Each strategy's last observed date against the as-of: a read-only table for the operator.

    A row's end is the shorter of its model and its account series, so a lag is not by itself a fault;
    it is what the operator reads after a build instead of remembering which strategies lag.
    """

    rows: list[dict[str, Any]] = []
    for item in strategies:
        end: str | None = None
        for holder in (
            item.get("return_reconciliation"),
            item.get("account_live_return_summary"),
            item,
        ):
            if isinstance(holder, Mapping) and isinstance(
                holder.get("observed_end"), str
            ):
                end = holder["observed_end"]
                break
        rows.append(
            {
                "as_of_date": as_of.isoformat(),
                "lag_days": (as_of - date.fromisoformat(end)).days if end else None,
                "observed_end": end,
                "strategy_id": item.get("strategy_id"),
            }
        )
    return rows


def print_observed_end_table(table: Iterable[Mapping[str, Any]]) -> None:
    for row in table:
        print(
            f"observed_end {row['strategy_id']}: {row['observed_end']} "
            f"(as-of {row['as_of_date']}, lag {row['lag_days']} d)",
            file=sys.stderr,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--p123-generation-root", type=Path, required=True)
    parser.add_argument("--ibkr-generation-root", type=Path, required=True)
    parser.add_argument("--ibkr-xml-root", type=Path, required=True)
    parser.add_argument("--ibkr-current-xml", type=Path, required=True)
    parser.add_argument("--schwab-catalog", type=Path, required=True)
    parser.add_argument("--provider-ledger-root", type=Path, required=True)
    parser.add_argument("--tt-workbook", type=Path)
    parser.add_argument("--tt-source-manifest", type=Path, required=True)
    parser.add_argument("--grizzly-signals", type=Path, required=True)
    parser.add_argument("--grizzly-blended-history", type=Path)
    parser.add_argument("--spxl-market-data", type=Path, required=True)
    parser.add_argument("--as-of-date", required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        require_current_interpreter("the implementation reconciliation")
    except InterpreterRefusal as exc:
        print(f"portfolio-implementation-reconciliation: FAIL: {exc}", file=sys.stderr)
        return 2
    try:
        content = build_reconciliation(
            p123_generation_root=args.p123_generation_root,
            ibkr_generation_root=args.ibkr_generation_root,
            ibkr_xml_root=args.ibkr_xml_root,
            ibkr_current_xml=args.ibkr_current_xml,
            schwab_catalog_path=args.schwab_catalog,
            provider_ledger_root=args.provider_ledger_root,
            tt_workbook=args.tt_workbook,
            tt_source_manifest=args.tt_source_manifest,
            grizzly_signals=args.grizzly_signals,
            grizzly_blended_history=args.grizzly_blended_history,
            spxl_market_data=args.spxl_market_data,
            as_of_date=args.as_of_date,
        )
        _write_exact(args.output, content)
    except (ImplementationReconciliationError, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    payload = json.loads(content)
    table = observed_end_table(
        payload["strategies"], date.fromisoformat(str(payload["as_of_date"]))
    )
    print_observed_end_table(table)
    print(
        json.dumps(
            {
                "observed_end_vs_as_of": table,
                "output": str(args.output),
                "reconciliation_id": payload["reconciliation_id"],
                "strategies": [item["strategy_id"] for item in payload["strategies"]],
                "verification": payload["verification"],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
