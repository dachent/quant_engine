"""Build and publish coverage-aware portfolio dependence matrices."""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
from typing import Any, Final, Mapping, Sequence, cast

import numpy as np
import numpy.typing as npt

from quant_engine.core import check_entry_interpreter
from quant_engine.core import (
    AdapterIdentity,
    CoverageClaim,
    CoverageStatus,
    CurrentPointer,
    GenerationManifest,
    SourceArtifact,
    VerificationStatus,
    hash_file,
    publish_generation,
    rename_directory_with_retry,
)
from quant_engine.core.contracts import canonical_json_bytes
from quant_engine.portfolio_ledger import decimal_text


BUILDER_VERSION: Final = "1.6.0"
TRADING_OBSERVATION_HORIZONS: Final = (5, 21, 22, 63, 126, 130, 252, 260)
RETURN_HEADERS: Final = ("series_id", "date", "return", "evidence_layer")
RETURN_HEADERS_V2: Final = (*RETURN_HEADERS, "strategy_version")
EVIDENCE_LAYERS: Final = {
    "ACCOUNT_LIVE",
    "MODEL_LIVE",
    "PROVIDER_LIVE",
    "OFFICIAL_VEHICLE",
    "PREDECESSOR",
    "SHADOW_OOS",
    "BACKTEST",
    "CONCEPTUAL_STRESS",
}

FloatArray = npt.NDArray[np.float64]


class CorrelationError(ValueError):
    """The specification, input evidence, or dependence output is invalid."""


@dataclass(frozen=True)
class SourceDefinition:
    artifact_id: str
    relative_path: str
    expected_sha256: str
    expected_size_bytes: int
    schema_name: str
    schema_version: str


@dataclass(frozen=True)
class ReturnRow:
    day: date
    value: float
    evidence_layer: str
    strategy_version: str | None = None
    canonical_value: str | None = None


@dataclass(frozen=True)
class AcceptedSpan:
    """One accepted multi-day return over a gap with no daily rows (never a daily row)."""

    start_date: date
    end_date: date
    value: float
    canonical_value: str


@dataclass(frozen=True)
class EvidenceModeSeries:
    series_id: str
    live_evidence_layer: str
    strategy_version: str
    live_version_ref: str | None = None
    accepted_spans: tuple[AcceptedSpan, ...] = ()


@dataclass(frozen=True)
class Prior:
    left: str
    right: str
    value: float
    evidence_note: str


@dataclass(frozen=True)
class ImplementationMapping:
    series_id: str
    instruments: tuple[str, ...]
    providers: tuple[str, ...]
    venues: tuple[str, ...]
    scope: str = "FULL_INSTRUMENT_PROVIDER_VENUE"


@dataclass(frozen=True)
class StressComponent:
    series_id: str
    allocation_weight: float
    adverse_loss_fraction: float
    # inputs of the rule that computed the loss; absent for a hand-written spec
    adverse_loss_basis: dict[str, Any] | None = None


@dataclass(frozen=True)
class Specification:
    schema_version: int
    as_of_date: date
    source: SourceDefinition
    series_ids: tuple[str, ...]
    minimum_observations: int
    minimum_downside_observations: int
    rolling_window: int
    minimum_rolling_windows: int
    tail_quantile: float
    full_observed_weight_observations: int
    maximum_observed_weight: float
    stress_uplift: float
    stress_cap: float
    eigenvalue_floor: float
    priors: tuple[Prior, ...]
    implementation_mappings: tuple[ImplementationMapping, ...]
    stress_components: tuple[StressComponent, ...]
    expected_correlation_one_loss: float
    correlation_one_tolerance: float
    evidence_mode_series: tuple[EvidenceModeSeries, ...]
    # the cutoff the weights were taken at and the systematic cash beside them; absent for
    # a specification whose weights are normalized over the strategies alone
    current_weights: dict[str, str] | None = None


def _strict_keys(value: Mapping[str, Any], expected: set[str], name: str) -> None:
    actual = set(value)
    if actual != expected:
        raise CorrelationError(
            f"{name} keys differ: missing={sorted(expected - actual)}, "
            f"unexpected={sorted(actual - expected)}"
        )


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CorrelationError(f"{name} must be an object")
    return cast(dict[str, Any], value)


def _objects(value: object, name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise CorrelationError(f"{name} must be an array")
    return [_object(item, f"{name}[]") for item in value]


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CorrelationError(f"{name} must be non-empty text")
    return value.strip()


def _integer(value: object, name: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise CorrelationError(f"{name} must be an integer >= {minimum}")
    return value


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise CorrelationError(f"{name} must be finite numeric text or a number")
    try:
        accepted = float(value)
    except ValueError as exc:
        raise CorrelationError(f"{name} must be numeric") from exc
    if not math.isfinite(accepted):
        raise CorrelationError(f"{name} must be finite")
    return accepted


def _canonical_decimal(value: object, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise CorrelationError(f"{name} must be finite numeric text or a number")
    try:
        accepted = Decimal(str(value))
    except InvalidOperation as exc:
        raise CorrelationError(f"{name} must be numeric") from exc
    if not accepted.is_finite():
        raise CorrelationError(f"{name} must be finite")
    return decimal_text(accepted)


def _canonical_series_sha256(rows: Sequence[ReturnRow]) -> str:
    payload: list[dict[str, str]] = []
    for row in sorted(rows, key=lambda item: item.day):
        if row.canonical_value is None:
            raise CorrelationError("canonical return value is unavailable")
        payload.append({"date": row.day.isoformat(), "return": row.canonical_value})
    encoded = (
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _bounded(
    value: object,
    name: str,
    *,
    minimum: float,
    maximum: float,
    lower_inclusive: bool = True,
) -> float:
    accepted = _finite(value, name)
    lower_ok = accepted >= minimum if lower_inclusive else accepted > minimum
    if not lower_ok or accepted > maximum:
        raise CorrelationError(f"{name} is outside its accepted range")
    return accepted


def _day(value: object, name: str) -> date:
    accepted = _text(value, name)
    try:
        parsed = date.fromisoformat(accepted)
    except ValueError as exc:
        raise CorrelationError(f"{name} must be a canonical ISO date") from exc
    if parsed.isoformat() != accepted:
        raise CorrelationError(f"{name} must be a canonical ISO date")
    return parsed


def _portable(value: object, name: str) -> str:
    accepted = _text(value, name)
    path = PurePosixPath(accepted)
    if (
        path.is_absolute()
        or "\\" in accepted
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise CorrelationError(f"{name} must be a portable relative path")
    return accepted


def _source_definition(value: object) -> SourceDefinition:
    source = _object(value, "return_source")
    _strict_keys(
        source,
        {
            "artifact_id",
            "expected_sha256",
            "expected_size_bytes",
            "relative_path",
            "schema_name",
            "schema_version",
        },
        "return_source",
    )
    digest = _text(source["expected_sha256"], "return_source.expected_sha256")
    if len(digest) != 64 or any(
        character not in "0123456789abcdef" for character in digest
    ):
        raise CorrelationError(
            "return_source.expected_sha256 must be lower-case SHA-256"
        )
    return SourceDefinition(
        artifact_id=_portable(source["artifact_id"], "return_source.artifact_id"),
        relative_path=_portable(source["relative_path"], "return_source.relative_path"),
        expected_sha256=digest,
        expected_size_bytes=_integer(
            source["expected_size_bytes"], "return_source.expected_size_bytes"
        ),
        schema_name=_text(source["schema_name"], "return_source.schema_name"),
        schema_version=_text(source["schema_version"], "return_source.schema_version"),
    )


def _prior(value: Mapping[str, Any], index: int) -> Prior:
    name = f"conceptual_priors[{index}]"
    _strict_keys(value, {"evidence_note", "left", "right", "value"}, name)
    left = _text(value["left"], f"{name}.left")
    right = _text(value["right"], f"{name}.right")
    if left >= right:
        raise CorrelationError(f"{name} must use canonical left < right ordering")
    return Prior(
        left=left,
        right=right,
        value=_bounded(value["value"], f"{name}.value", minimum=-1.0, maximum=1.0),
        evidence_note=_text(value["evidence_note"], f"{name}.evidence_note"),
    )


def _strings(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise CorrelationError(f"{name} must be an array")
    accepted = tuple(sorted({_text(item, f"{name}[]") for item in value}))
    return accepted


def _implementation_mapping(
    value: Mapping[str, Any], index: int
) -> ImplementationMapping:
    name = f"implementation_mappings[{index}]"
    required = {"instruments", "providers", "series_id", "venues"}
    if not required <= set(value) <= required | {"scope"}:
        raise CorrelationError(f"{name} keys differ")
    scope = value.get("scope", "FULL_INSTRUMENT_PROVIDER_VENUE")
    if scope not in {
        "FULL_INSTRUMENT_PROVIDER_VENUE",
        "CENSUS_PROVIDER_LANE_ONLY",
    }:
        raise CorrelationError(f"{name}.scope is unsupported")
    return ImplementationMapping(
        series_id=_text(value["series_id"], f"{name}.series_id"),
        instruments=_strings(value["instruments"], f"{name}.instruments"),
        providers=_strings(value["providers"], f"{name}.providers"),
        venues=_strings(value["venues"], f"{name}.venues"),
        scope=str(scope),
    )


def _stress_component(value: Mapping[str, Any], index: int) -> StressComponent:
    name = f"correlation_one.components[{index}]"
    _strict_keys(
        {key: item for key, item in value.items() if key != "adverse_loss_basis"},
        {"adverse_loss_fraction", "allocation_weight", "series_id"},
        name,
    )
    basis = value.get("adverse_loss_basis")
    if basis is not None and not isinstance(basis, dict):
        raise CorrelationError(f"{name}.adverse_loss_basis must be an object")
    return StressComponent(
        adverse_loss_basis=cast("dict[str, Any] | None", basis),
        series_id=_text(value["series_id"], f"{name}.series_id"),
        allocation_weight=_bounded(
            value["allocation_weight"],
            f"{name}.allocation_weight",
            minimum=0.0,
            maximum=1.0,
        ),
        adverse_loss_fraction=_bounded(
            value["adverse_loss_fraction"],
            f"{name}.adverse_loss_fraction",
            minimum=0.0,
            maximum=1.0,
        ),
    )


def _evidence_mode_definition(
    value: Mapping[str, Any], index: int
) -> EvidenceModeSeries:
    name = f"evidence_mode_series[{index}]"
    actual_keys = set(value)
    required = {"live_evidence_layer", "series_id", "strategy_version"}
    optional = {"live_version_ref", "accepted_spans"}
    if not required <= actual_keys <= required | optional:
        raise CorrelationError(
            f"{name} keys differ: missing={sorted(required - actual_keys)}, "
            f"unexpected={sorted(actual_keys - required - optional)}"
        )
    live_layer = _text(value["live_evidence_layer"], f"{name}.live_evidence_layer")
    if live_layer not in {"ACCOUNT_LIVE", "PROVIDER_LIVE", "OFFICIAL_VEHICLE"}:
        raise CorrelationError(
            f"{name}.live_evidence_layer is not an accepted live layer"
        )
    live_version_ref = value.get("live_version_ref")
    if live_version_ref is not None:
        live_version_ref = _text(live_version_ref, f"{name}.live_version_ref")
    spans: list[AcceptedSpan] = []
    for position, raw in enumerate(
        _objects(value.get("accepted_spans", []), f"{name}.accepted_spans")
    ):
        span_name = f"{name}.accepted_spans[{position}]"
        _strict_keys(raw, {"end_date", "return", "start_date"}, span_name)
        start = _day(raw["start_date"], f"{span_name}.start_date")
        end = _day(raw["end_date"], f"{span_name}.end_date")
        if (end - start).days < 2:
            raise CorrelationError(f"{span_name} does not span a gap")
        if spans and start < spans[-1].end_date:
            raise CorrelationError(f"{name}.accepted_spans overlap or are unordered")
        text = _text(raw["return"], f"{span_name}.return")
        span_value = _finite(text, f"{span_name}.return")
        if span_value <= -1.0:
            raise CorrelationError(f"{span_name}.return must be greater than -1")
        spans.append(
            AcceptedSpan(
                start,
                end,
                span_value,
                _canonical_decimal(text, f"{span_name}.return"),
            )
        )
    return EvidenceModeSeries(
        series_id=_text(value["series_id"], f"{name}.series_id"),
        live_evidence_layer=live_layer,
        strategy_version=_text(value["strategy_version"], f"{name}.strategy_version"),
        live_version_ref=live_version_ref,
        accepted_spans=tuple(spans),
    )


def _load_spec(path: Path) -> Specification:
    if path.is_symlink() or not path.is_file():
        raise CorrelationError("specification must be a regular local file")
    try:
        decoded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CorrelationError("specification is not readable UTF-8 JSON") from exc
    root = _object(decoded, "specification")
    raw_schema_version = root.get("schema_version")
    if isinstance(raw_schema_version, bool) or not isinstance(raw_schema_version, int):
        raise CorrelationError("specification schema_version is unsupported")
    schema_version = raw_schema_version
    expected_keys = {
        "as_of_date",
        "conceptual_priors",
        "correlation_one",
        "eigenvalue_floor",
        "full_observed_weight_observations",
        "implementation_mappings",
        "maximum_observed_weight",
        "minimum_downside_observations",
        "minimum_observations",
        "minimum_rolling_windows",
        "return_source",
        "rolling_window",
        "schema_version",
        "series_ids",
        "stress_cap",
        "stress_uplift",
        "tail_quantile",
    }
    if schema_version == 2:
        expected_keys.add("evidence_mode_series")
    _strict_keys(root, expected_keys, "specification")
    if schema_version not in {1, 2}:
        raise CorrelationError("specification schema_version is unsupported")
    raw_series = root["series_ids"]
    if not isinstance(raw_series, list):
        raise CorrelationError("series_ids must be an array")
    series_ids = tuple(_text(item, "series_ids[]") for item in raw_series)
    if len(series_ids) < 2 or len(set(series_ids)) != len(series_ids):
        raise CorrelationError("series_ids must contain at least two unique values")
    priors = tuple(
        _prior(item, index)
        for index, item in enumerate(
            _objects(root["conceptual_priors"], "conceptual_priors")
        )
    )
    prior_keys = {(item.left, item.right) for item in priors}
    if len(prior_keys) != len(priors):
        raise CorrelationError("conceptual prior pairs must be unique")
    expected_pairs = {
        tuple(sorted((left, right)))
        for index, left in enumerate(series_ids)
        for right in series_ids[index + 1 :]
    }
    if prior_keys != expected_pairs:
        raise CorrelationError("conceptual priors must cover every requested pair")
    mappings = tuple(
        _implementation_mapping(item, index)
        for index, item in enumerate(
            _objects(root["implementation_mappings"], "implementation_mappings")
        )
    )
    if len({item.series_id for item in mappings}) != len(mappings):
        raise CorrelationError("implementation mappings must have unique series IDs")
    unknown_mappings = {item.series_id for item in mappings} - set(series_ids)
    if unknown_mappings:
        raise CorrelationError("implementation mapping references an unknown series")
    correlation_one = _object(root["correlation_one"], "correlation_one")
    _strict_keys(
        {
            key: item
            for key, item in correlation_one.items()
            if key != "current_weights"
        },
        {"components", "expected_loss", "tolerance"},
        "correlation_one",
    )
    current_weights: dict[str, str] | None = None
    cash_weight = 0.0
    if "current_weights" in correlation_one:
        name = "correlation_one.current_weights"
        raw_current = _object(correlation_one["current_weights"], name)
        _strict_keys(raw_current, {"as_of_date", "unallocated_cash_weight"}, name)
        cash_weight = _bounded(
            raw_current["unallocated_cash_weight"],
            f"{name}.unallocated_cash_weight",
            minimum=0.0,
            maximum=1.0,
        )
        current_weights = {
            "as_of_date": _day(
                raw_current["as_of_date"], f"{name}.as_of_date"
            ).isoformat(),
            "unallocated_cash_weight": cast(str, _number(cash_weight)),
        }
    components = tuple(
        _stress_component(item, index)
        for index, item in enumerate(
            _objects(correlation_one["components"], "correlation_one.components")
        )
    )
    if len({item.series_id for item in components}) != len(components):
        raise CorrelationError("correlation-one components must have unique series IDs")
    if {item.series_id for item in components} != set(series_ids):
        raise CorrelationError(
            "correlation-one components must cover all requested series"
        )
    if not math.isclose(
        sum(item.allocation_weight for item in components) + cash_weight,
        1.0,
        rel_tol=0.0,
        abs_tol=1e-9,
    ):
        raise CorrelationError("correlation-one allocation weights must sum to one")
    rolling_window = _integer(root["rolling_window"], "rolling_window", minimum=2)
    minimum_observations = _integer(
        root["minimum_observations"], "minimum_observations", minimum=3
    )
    if rolling_window < minimum_observations:
        raise CorrelationError("rolling_window cannot be below minimum_observations")
    evidence_mode_series = tuple(
        _evidence_mode_definition(item, index)
        for index, item in enumerate(
            _objects(root.get("evidence_mode_series", []), "evidence_mode_series")
        )
    )
    as_of = _day(root["as_of_date"], "as_of_date")
    for definition in evidence_mode_series:
        if any(span.end_date > as_of for span in definition.accepted_spans):
            raise CorrelationError("an accepted span ends after as_of_date")
    if schema_version == 2:
        if len({item.series_id for item in evidence_mode_series}) != len(
            evidence_mode_series
        ):
            raise CorrelationError("evidence mode series IDs must be unique")
        if {item.series_id for item in evidence_mode_series} != set(series_ids):
            raise CorrelationError(
                "evidence mode definitions must cover every requested series"
            )
    return Specification(
        schema_version=schema_version,
        as_of_date=_day(root["as_of_date"], "as_of_date"),
        source=_source_definition(root["return_source"]),
        series_ids=series_ids,
        minimum_observations=minimum_observations,
        minimum_downside_observations=_integer(
            root["minimum_downside_observations"],
            "minimum_downside_observations",
            minimum=3,
        ),
        rolling_window=rolling_window,
        minimum_rolling_windows=_integer(
            root["minimum_rolling_windows"], "minimum_rolling_windows", minimum=1
        ),
        tail_quantile=_bounded(
            root["tail_quantile"],
            "tail_quantile",
            minimum=0.0,
            maximum=0.5,
            lower_inclusive=False,
        ),
        full_observed_weight_observations=_integer(
            root["full_observed_weight_observations"],
            "full_observed_weight_observations",
            minimum=1,
        ),
        maximum_observed_weight=_bounded(
            root["maximum_observed_weight"],
            "maximum_observed_weight",
            minimum=0.0,
            maximum=1.0,
        ),
        stress_uplift=_bounded(
            root["stress_uplift"], "stress_uplift", minimum=0.0, maximum=2.0
        ),
        stress_cap=_bounded(
            root["stress_cap"], "stress_cap", minimum=-1.0, maximum=1.0
        ),
        eigenvalue_floor=_bounded(
            root["eigenvalue_floor"],
            "eigenvalue_floor",
            minimum=0.0,
            maximum=0.01,
            lower_inclusive=False,
        ),
        priors=priors,
        implementation_mappings=mappings,
        stress_components=components,
        expected_correlation_one_loss=_bounded(
            correlation_one["expected_loss"],
            "correlation_one.expected_loss",
            minimum=0.0,
            maximum=1.0,
        ),
        correlation_one_tolerance=_bounded(
            correlation_one["tolerance"],
            "correlation_one.tolerance",
            minimum=0.0,
            maximum=0.1,
        ),
        evidence_mode_series=evidence_mode_series,
        current_weights=current_weights,
    )


def _source_path(root: Path, relative_path: str) -> Path:
    resolved_root = root.resolve()
    path = (resolved_root / PurePosixPath(relative_path)).resolve()
    if not path.is_relative_to(resolved_root):
        raise CorrelationError("source path escapes source root")
    if path.is_symlink() or not path.is_file():
        raise CorrelationError("source path must be a regular local file")
    return path


def _verify_source(root: Path, definition: SourceDefinition) -> Path:
    path = _source_path(root, definition.relative_path)
    digest, size = hash_file(path)
    if digest != definition.expected_sha256 or size != definition.expected_size_bytes:
        raise CorrelationError(
            "return source hash or size differs from the specification"
        )
    return path


def _read_returns(
    path: Path, as_of_date: date, schema_version: int = 1
) -> dict[str, list[ReturnRow]]:
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        expected_headers = RETURN_HEADERS if schema_version == 1 else RETURN_HEADERS_V2
        if tuple(reader.fieldnames or ()) != expected_headers:
            raise CorrelationError("return CSV headers differ from the closed contract")
        grouped: dict[str, list[ReturnRow]] = {}
        layers: dict[str, str] = {}
        seen: set[tuple[str, date, str]] = set()
        for line_number, row in enumerate(reader, start=2):
            series_id = _text(row["series_id"], f"return line {line_number} series_id")
            day = _day(row["date"], f"return line {line_number} date")
            if day > as_of_date:
                raise CorrelationError("return observation follows as_of_date")
            value_name = f"return line {line_number} return"
            value = _finite(row["return"], value_name)
            canonical_value = _canonical_decimal(row["return"], value_name)
            layer = _text(
                row["evidence_layer"], f"return line {line_number} evidence_layer"
            )
            if layer not in EVIDENCE_LAYERS:
                raise CorrelationError("return evidence layer is unsupported")
            if (
                schema_version == 1
                and series_id in layers
                and layers[series_id] != layer
            ):
                raise CorrelationError("one series cannot mix evidence layers")
            layers[series_id] = layer
            strategy_version = (
                None
                if schema_version == 1
                else _text(
                    row["strategy_version"],
                    f"return line {line_number} strategy_version",
                )
            )
            key = (series_id, day, layer)
            if key in seen:
                raise CorrelationError(
                    "return series contains a duplicate date within an evidence layer"
                )
            seen.add(key)
            grouped.setdefault(series_id, []).append(
                ReturnRow(day, value, layer, strategy_version, canonical_value)
            )
    if not grouped:
        raise CorrelationError("return source contains no observations")
    for rows in grouped.values():
        rows.sort(key=lambda item: item.day)
    return grouped


def _mode_composition(
    *,
    definition: EvidenceModeSeries,
    mode: str,
    status: str,
    live_rows: Sequence[ReturnRow],
    backtest_rows_used: Sequence[ReturnRow],
    backtest_rows_excluded: int,
    ignored_version_observations: int,
    live_layer: str | None = None,
    layer_flags: Sequence[str] = (),
) -> dict[str, object]:
    combined = sorted([*live_rows, *backtest_rows_used], key=lambda item: item.day)
    layers_present = [
        *(["BACKTEST"] if backtest_rows_used else []),
        *([live_layer or definition.live_evidence_layer] if live_rows else []),
    ]
    return {
        "backtest_evidence_layer": "BACKTEST",
        "backtest_observations_excluded_at_or_after_live_inception": (
            backtest_rows_excluded
        ),
        "backtest_observations_used": len(backtest_rows_used),
        "evidence_mode": mode,
        "ignored_other_version_observations": ignored_version_observations,
        "canonical_live_series_sha256": _canonical_series_sha256(live_rows)
        if live_rows
        else None,
        "layer_flags": list(layer_flags),
        "layers_present": layers_present,
        "live_evidence_layer": live_layer or definition.live_evidence_layer,
        "live_inception": live_rows[0].day.isoformat() if live_rows else None,
        "live_observations": len(live_rows),
        "live_version_ref": definition.live_version_ref,
        "observed_end": combined[-1].day.isoformat() if combined else None,
        "observed_start": combined[0].day.isoformat() if combined else None,
        "series_id": definition.series_id,
        "status": status,
        "strategy_version": definition.strategy_version,
    }


def _evidence_mode_returns(
    spec: Specification,
    raw_returns: Mapping[str, list[ReturnRow]],
) -> tuple[
    dict[str, dict[str, list[ReturnRow]]],
    dict[str, dict[str, dict[str, object]]],
]:
    modes: dict[str, dict[str, list[ReturnRow]]] = {
        "LIVE_ONLY": {},
        "LIVE_PLUS_BACKTEST": {},
    }
    compositions: dict[str, dict[str, dict[str, object]]] = {
        "LIVE_ONLY": {},
        "LIVE_PLUS_BACKTEST": {},
    }
    for definition in spec.evidence_mode_series:
        raw = raw_returns.get(definition.series_id, [])
        version_rows = [
            item for item in raw if item.strategy_version == definition.strategy_version
        ]
        ignored_versions = len(raw) - len(version_rows)
        live = sorted(
            (
                item
                for item in version_rows
                if item.evidence_layer == definition.live_evidence_layer
            ),
            key=lambda item: item.day,
        )
        if not live:
            unavailable = _mode_composition(
                definition=definition,
                mode="LIVE_ONLY",
                status="UNAVAILABLE_MISSING_VERSION_MATCHED_LIVE",
                live_rows=(),
                backtest_rows_used=(),
                backtest_rows_excluded=0,
                ignored_version_observations=ignored_versions,
            )
            compositions["LIVE_ONLY"][definition.series_id] = unavailable
            compositions["LIVE_PLUS_BACKTEST"][definition.series_id] = {
                **unavailable,
                "evidence_mode": "LIVE_PLUS_BACKTEST",
            }
            continue
        live_derived = [
            ReturnRow(
                item.day,
                item.value,
                "LIVE_ONLY",
                item.strategy_version,
                item.canonical_value,
            )
            for item in live
        ]
        modes["LIVE_ONLY"][definition.series_id] = live_derived
        compositions["LIVE_ONLY"][definition.series_id] = _mode_composition(
            definition=definition,
            mode="LIVE_ONLY",
            status="AVAILABLE_LIVE_ONLY",
            live_rows=live,
            backtest_rows_used=(),
            backtest_rows_excluded=0,
            ignored_version_observations=ignored_versions,
        )

        # The research series is backtest strictly before model-live inception plus
        # the MODEL_LIVE record; the account is never in it.  A strategy without a
        # model-live source keeps backtest plus account, flagged, never annualised.
        model = sorted(
            (item for item in version_rows if item.evidence_layer == "MODEL_LIVE"),
            key=lambda item: item.day,
        )
        research_live = model or live
        research_layer = "MODEL_LIVE" if model else definition.live_evidence_layer
        research_flags = () if model else ("NO_MODEL_LIVE_LAYER",)
        first_live = research_live[0].day
        backtest = sorted(
            (item for item in version_rows if item.evidence_layer == "BACKTEST"),
            key=lambda item: item.day,
        )
        eligible_backtest = [item for item in backtest if item.day < first_live]
        excluded_backtest = len(backtest) - len(eligible_backtest)
        research_rows = [
            ReturnRow(
                item.day,
                item.value,
                "LIVE_PLUS_OPTIONAL_BACKTEST",
                item.strategy_version,
                item.canonical_value,
            )
            for item in (*eligible_backtest, *research_live)
        ]
        modes["LIVE_PLUS_BACKTEST"][definition.series_id] = research_rows
        if model:
            status = (
                "AVAILABLE_BACKTEST_PREHISTORY_PLUS_MODEL_LIVE"
                if eligible_backtest
                else "AVAILABLE_MODEL_LIVE_ONLY_NO_MATCHED_BACKTEST_PREHISTORY"
            )
        else:
            status = (
                "AVAILABLE_BACKTEST_PREHISTORY_PLUS_LIVE"
                if eligible_backtest
                else "AVAILABLE_LIVE_ONLY_NO_MATCHED_BACKTEST_PREHISTORY"
            )
        compositions["LIVE_PLUS_BACKTEST"][definition.series_id] = _mode_composition(
            definition=definition,
            mode="LIVE_PLUS_BACKTEST",
            status=status,
            live_rows=research_live,
            backtest_rows_used=eligible_backtest,
            backtest_rows_excluded=excluded_backtest,
            ignored_version_observations=ignored_versions,
            live_layer=research_layer,
            layer_flags=research_flags,
        )
    return modes, compositions


def _backtest_observations(composition: Mapping[str, object] | None) -> int | None:
    """Backtest observations a mode used; 0 without a composition (the rows decide),
    None (fail closed) when a composition exists but does not state the count."""

    if composition is None:
        return 0
    value = composition.get("backtest_observations_used")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _number(value: float | np.floating[Any] | None) -> str | None:
    if value is None:
        return None
    accepted = float(value)
    if not math.isfinite(accepted):
        raise CorrelationError("dependence result is non-finite")
    if abs(accepted) < 5e-16:
        accepted = 0.0
    return format(accepted, ".12g")


ANNUALIZATION_BASIS: Final = "ACT_365_FROM_OPENING_CLOSE"
# layers whose rows are a realised record; anything else (BACKTEST, SHADOW_OOS,
# PREDECESSOR, CONCEPTUAL_STRESS) is hypothetical or out of sample and never
# annualised.  The mode-derived labels carry their backtest count in the composition.
_ANNUALISABLE_LAYERS: Final = frozenset(
    {
        "ACCOUNT_LIVE",
        "PROVIDER_LIVE",
        "OFFICIAL_VEHICLE",
        "LIVE_ONLY",
        "LIVE_PLUS_OPTIONAL_BACKTEST",
    }
)
MINIMUM_ANNUALISATION_DAYS: Final = 365


def _annualised_headline_status(
    window_days: int, backtest_observations: int | None
) -> str:
    """The one rule (#904 items 3 and 10) over a series' own composition.

    An annualised figure exists from 365 days and never on a series that contains
    any hypothetical backtest observation, whatever the strategy is called.  An
    unknown composition fails closed.
    """

    if backtest_observations is None:
        return "SUPPRESSED_COMPOSITION_UNKNOWN"
    if backtest_observations > 0:
        return "SUPPRESSED_INCLUDES_BACKTEST"
    if window_days < MINIMUM_ANNUALISATION_DAYS:
        return "SUPPRESSED_UNDER_365D"
    return "AVAILABLE"


def _performance_summary(
    rows: Sequence[ReturnRow],
    backtest_observations: int | None = 0,
    spans: Sequence[AcceptedSpan] = (),
) -> dict[str, object]:
    """Compound one accepted evidence-mode path into reproducible statistics.

    The window opens at the close before the first return (one median interval
    earlier), ACT/365, geometric: the same convention as every other CAGR.
    ``spans`` are the accepted multi-day returns over gaps the daily rows do not
    cover (#904 item 9); each compounds once at its end date, so the cumulative
    return is the accepted one, not the daily rows alone.  They are never daily
    rows and never enter the correlations.
    """

    accepted = sorted(rows, key=lambda item: item.day)
    if backtest_observations is not None:
        # the rows' own layer counts too: a path that still carries BACKTEST rows
        # is hypothetical whatever the composition block says
        backtest_observations = max(
            backtest_observations,
            sum(
                1
                for item in accepted
                if item.evidence_layer not in _ANNUALISABLE_LAYERS
            ),
        )
    if not accepted:
        return {
            "annualization_basis": ANNUALIZATION_BASIS,
            "annualization_status": "UNAVAILABLE_NO_ACCEPTED_OBSERVATIONS",
            "cagr": None,
            "cumulative_return": None,
            "maximum_drawdown": None,
            "observed_end": None,
            "observed_start": None,
            "return_observations": 0,
            "status": "UNAVAILABLE_NO_ACCEPTED_OBSERVATIONS",
        }
    wealth = 1.0
    peak = 1.0
    maximum_drawdown = 0.0
    for span in spans:
        if span.start_date < accepted[0].day:
            raise CorrelationError("an accepted span starts before the first daily row")
        if any(span.start_date < item.day <= span.end_date for item in accepted):
            # a span replaces a gap; a daily row inside it would count the same days twice
            raise CorrelationError("an accepted span covers a day that has a daily row")
    steps = sorted(
        [(item.day, item.value) for item in accepted]
        + [(span.end_date, span.value) for span in spans],
        key=lambda step: step[0],
    )
    for _day_of_step, value in steps:
        if value <= -1.0:
            raise CorrelationError("period return must be greater than -1")
        wealth *= 1.0 + value
        peak = max(peak, wealth)
        maximum_drawdown = min(maximum_drawdown, wealth / peak - 1.0)
    gaps = sorted(
        (later.day - earlier.day).days for earlier, later in zip(accepted, accepted[1:])
    )
    opening_gap = max(gaps[len(gaps) // 2], 1) if gaps else 1
    window_start = accepted[0].day - timedelta(days=opening_gap)
    if spans:
        window_start = min(window_start, spans[0].start_date)
    window_end = (
        max(accepted[-1].day, spans[-1].end_date) if spans else accepted[-1].day
    )
    elapsed_days = (window_end - window_start).days
    annualisation = _annualised_headline_status(elapsed_days, backtest_observations)
    cagr = (
        math.pow(wealth, 365.0 / elapsed_days) - 1.0
        if annualisation == "AVAILABLE"
        else None
    )
    return {
        "annualization_basis": ANNUALIZATION_BASIS,
        "annualization_status": annualisation,
        "accepted_spans": len(spans),
        "backtest_observations": backtest_observations,
        "window_days": elapsed_days,
        "cagr": _number(cagr),
        "cumulative_return": _number(wealth - 1.0),
        "maximum_drawdown": _number(maximum_drawdown),
        "observed_end": window_end.isoformat(),
        "observed_start": accepted[0].day.isoformat(),
        "return_observations": len(accepted),
        "status": "AVAILABLE",
    }


def _pearson(left: FloatArray, right: FloatArray) -> float | None:
    if len(left) < 2 or float(np.std(left)) <= 1e-15 or float(np.std(right)) <= 1e-15:
        return None
    return float(np.corrcoef(left, right)[0, 1])


def _ranks(values: FloatArray) -> FloatArray:
    order = np.argsort(values, kind="mergesort")
    result = np.empty(len(values), dtype=np.float64)
    cursor = 0
    while cursor < len(values):
        end = cursor + 1
        while end < len(values) and values[order[end]] == values[order[cursor]]:
            end += 1
        average = (cursor + 1 + end) / 2.0
        result[order[cursor:end]] = average
        cursor = end
    return result


def _spearman(left: FloatArray, right: FloatArray) -> float | None:
    return _pearson(_ranks(left), _ranks(right))


def _quantile(values: FloatArray, probability: float) -> float:
    return float(np.quantile(values, probability, method="linear"))


def _rolling(
    left: FloatArray, right: FloatArray, spec: Specification
) -> dict[str, object]:
    if len(left) < spec.rolling_window:
        return {
            "available_windows": 0,
            "latest": None,
            "maximum": None,
            "mean": None,
            "minimum": None,
            "status": "UNAVAILABLE_INSUFFICIENT_HISTORY",
            "window_observations": spec.rolling_window,
        }
    values = [
        value
        for start in range(0, len(left) - spec.rolling_window + 1)
        if (
            value := _pearson(
                left[start : start + spec.rolling_window],
                right[start : start + spec.rolling_window],
            )
        )
        is not None
    ]
    if len(values) < spec.minimum_rolling_windows:
        return {
            "available_windows": len(values),
            "latest": None,
            "maximum": None,
            "mean": None,
            "minimum": None,
            "status": "UNAVAILABLE_INSUFFICIENT_VALID_WINDOWS",
            "window_observations": spec.rolling_window,
        }
    return {
        "available_windows": len(values),
        "latest": _number(values[-1]),
        "maximum": _number(max(values)),
        "mean": _number(float(np.mean(values))),
        "minimum": _number(min(values)),
        "status": "AVAILABLE",
        "window_observations": spec.rolling_window,
    }


def _horizon_results(
    dates: Sequence[date], left: FloatArray, right: FloatArray
) -> dict[str, dict[str, object]]:
    results: dict[str, dict[str, object]] = {}
    for horizon in TRADING_OBSERVATION_HORIZONS:
        if len(dates) < horizon:
            results[str(horizon)] = {
                "correlation": None,
                "observations": len(dates),
                "observed_end": dates[-1].isoformat() if dates else None,
                "observed_start": dates[0].isoformat() if dates else None,
                "status": "UNAVAILABLE_INSUFFICIENT_HISTORY",
                "window_observations": horizon,
            }
            continue
        window_left = left[-horizon:]
        window_right = right[-horizon:]
        correlation = _pearson(window_left, window_right)
        results[str(horizon)] = {
            "correlation": _number(correlation),
            "observations": horizon,
            "observed_end": dates[-1].isoformat(),
            "observed_start": dates[-horizon].isoformat(),
            "status": (
                "AVAILABLE"
                if correlation is not None
                else "UNAVAILABLE_CONSTANT_SERIES"
            ),
            "window_observations": horizon,
        }
    return results


def _underwater_dates(
    rows: Sequence[ReturnRow], spans: Sequence[AcceptedSpan] = ()
) -> set[date]:
    wealth = 1.0
    high_water_mark = 1.0
    underwater: set[date] = set()
    # accepted spans move the wealth path over gaps; their days are never paired
    for day, value in sorted(
        [(row.day, row.value) for row in rows]
        + [(span.end_date, span.value) for span in spans]
    ):
        wealth *= 1.0 + value
        if wealth > high_water_mark:
            high_water_mark = wealth
        elif wealth < high_water_mark - 1e-14:
            underwater.add(day)
    return underwater


def _conditioned_correlation(
    dates: Sequence[date],
    left: FloatArray,
    right: FloatArray,
    mask: npt.NDArray[np.bool_],
    minimum_observations: int,
    definition: str,
) -> dict[str, object]:
    conditioned_dates = [
        day for day, accepted in zip(dates, mask, strict=True) if accepted
    ]
    conditioned_left = left[mask]
    conditioned_right = right[mask]
    correlation = (
        None
        if len(conditioned_dates) < minimum_observations
        else _pearson(conditioned_left, conditioned_right)
    )
    return {
        "conditioning_rule": definition,
        "correlation": _number(correlation),
        "observations": len(conditioned_dates),
        "observed_end": conditioned_dates[-1].isoformat()
        if conditioned_dates
        else None,
        "observed_start": conditioned_dates[0].isoformat()
        if conditioned_dates
        else None,
        "status": (
            "AVAILABLE"
            if correlation is not None
            else "UNAVAILABLE_INSUFFICIENT_OR_CONSTANT_DRAWDOWN"
        ),
    }


def _unavailable_cell(
    left: str,
    right: str,
    status: str,
    left_rows: Sequence[ReturnRow] | None,
    right_rows: Sequence[ReturnRow] | None,
) -> dict[str, object]:
    return {
        "coverage": {
            "common_observations": 0,
            "frequency": "DAILY_EXACT_DATE",
            "left_observations": len(left_rows or ()),
            "missing_from_left": 0,
            "missing_from_right": 0,
            "observed_end": None,
            "observed_start": None,
            "right_observations": len(right_rows or ()),
        },
        "downside": {
            "correlation": None,
            "observations": 0,
            "status": "UNAVAILABLE",
        },
        "joint_tail": {
            "joint_days": 0,
            "left_threshold": None,
            "multiple_vs_independence": None,
            "right_threshold": None,
            "status": "UNAVAILABLE",
        },
        "drawdown_regimes": {
            "both_strategies_underwater": {
                "conditioning_rule": "BOTH_WEALTH_INDICES_BELOW_PRIOR_RUNNING_HWM",
                "correlation": None,
                "observations": 0,
                "observed_end": None,
                "observed_start": None,
                "status": "UNAVAILABLE",
            },
            "either_strategy_underwater": {
                "conditioning_rule": "EITHER_WEALTH_INDEX_BELOW_PRIOR_RUNNING_HWM",
                "correlation": None,
                "observations": 0,
                "observed_end": None,
                "observed_start": None,
                "status": "UNAVAILABLE",
            },
        },
        "horizons": {
            str(horizon): {
                "correlation": None,
                "observations": 0,
                "observed_end": None,
                "observed_start": None,
                "status": "UNAVAILABLE",
                "window_observations": horizon,
            }
            for horizon in TRADING_OBSERVATION_HORIZONS
        },
        "left": left,
        "pearson": None,
        "right": right,
        "rolling_pearson": {
            "available_windows": 0,
            "latest": None,
            "maximum": None,
            "mean": None,
            "minimum": None,
            "status": "UNAVAILABLE",
            "window_observations": None,
        },
        "spearman": None,
        "status": status,
    }


def _observed_cell(
    left: str,
    right: str,
    left_rows: Sequence[ReturnRow] | None,
    right_rows: Sequence[ReturnRow] | None,
    spec: Specification,
) -> dict[str, object]:
    if not left_rows or not right_rows:
        return _unavailable_cell(
            left, right, "UNAVAILABLE_MISSING_SERIES", left_rows, right_rows
        )
    if left_rows[0].evidence_layer != right_rows[0].evidence_layer:
        return _unavailable_cell(
            left,
            right,
            "UNAVAILABLE_INCOMPATIBLE_EVIDENCE_LAYERS",
            left_rows,
            right_rows,
        )
    left_by_day = {item.day: item.value for item in left_rows}
    right_by_day = {item.day: item.value for item in right_rows}
    dates = sorted(
        day for day in set(left_by_day) & set(right_by_day) if day.weekday() < 5
    )
    coverage = {
        "common_observations": len(dates),
        "evidence_layer": left_rows[0].evidence_layer,
        "frequency": "WEEKDAY_OBSERVED_EXACT_DATE",
        "left_observations": len(left_rows),
        "missing_from_left": len(set(right_by_day) - set(left_by_day)),
        "missing_from_right": len(set(left_by_day) - set(right_by_day)),
        "observed_end": dates[-1].isoformat() if dates else None,
        "observed_start": dates[0].isoformat() if dates else None,
        "right_observations": len(right_rows),
    }
    if len(dates) < spec.minimum_observations:
        result = _unavailable_cell(
            left,
            right,
            "UNAVAILABLE_INSUFFICIENT_COMMON_HISTORY",
            left_rows,
            right_rows,
        )
        result["coverage"] = coverage
        return result
    left_values = np.asarray([left_by_day[day] for day in dates], dtype=np.float64)
    right_values = np.asarray([right_by_day[day] for day in dates], dtype=np.float64)
    pearson = _pearson(left_values, right_values)
    spearman = _spearman(left_values, right_values)
    if pearson is None:
        status = "UNAVAILABLE_CONSTANT_SERIES"
    else:
        status = "AVAILABLE"
    downside_mask = (left_values < 0.0) | (right_values < 0.0)
    downside_left = left_values[downside_mask]
    downside_right = right_values[downside_mask]
    downside_corr = (
        None
        if len(downside_left) < spec.minimum_downside_observations
        else _pearson(downside_left, downside_right)
    )
    left_threshold = _quantile(left_values, spec.tail_quantile)
    right_threshold = _quantile(right_values, spec.tail_quantile)
    joint_days = int(
        np.sum((left_values <= left_threshold) & (right_values <= right_threshold))
    )
    expected_joint = len(dates) * spec.tail_quantile**2
    span_index = {
        item.series_id: item.accepted_spans for item in spec.evidence_mode_series
    }
    left_underwater = _underwater_dates(left_rows, span_index.get(left, ()))
    right_underwater = _underwater_dates(right_rows, span_index.get(right, ()))
    left_drawdown = np.asarray(
        [day in left_underwater for day in dates], dtype=np.bool_
    )
    right_drawdown = np.asarray(
        [day in right_underwater for day in dates], dtype=np.bool_
    )
    return {
        "coverage": coverage,
        "downside": {
            "correlation": _number(downside_corr),
            "observations": len(downside_left),
            "status": (
                "AVAILABLE"
                if downside_corr is not None
                else "UNAVAILABLE_INSUFFICIENT_OR_CONSTANT_DOWNSIDE"
            ),
        },
        "joint_tail": {
            "joint_days": joint_days,
            "left_threshold": _number(left_threshold),
            "multiple_vs_independence": _number(
                None if expected_joint <= 0.0 else joint_days / expected_joint
            ),
            "right_threshold": _number(right_threshold),
            "status": "AVAILABLE",
        },
        "drawdown_regimes": {
            "both_strategies_underwater": _conditioned_correlation(
                dates,
                left_values,
                right_values,
                left_drawdown & right_drawdown,
                spec.minimum_downside_observations,
                "BOTH_WEALTH_INDICES_BELOW_PRIOR_RUNNING_HWM",
            ),
            "either_strategy_underwater": _conditioned_correlation(
                dates,
                left_values,
                right_values,
                left_drawdown | right_drawdown,
                spec.minimum_downside_observations,
                "EITHER_WEALTH_INDEX_BELOW_PRIOR_RUNNING_HWM",
            ),
        },
        "horizons": _horizon_results(dates, left_values, right_values),
        "left": left,
        "pearson": _number(pearson),
        "right": right,
        "rolling_pearson": _rolling(left_values, right_values, spec),
        "spearman": _number(spearman),
        "status": status,
    }


def _nearest_correlation(matrix: FloatArray, floor: float) -> FloatArray:
    symmetric = (matrix + matrix.T) / 2.0
    values, vectors = np.linalg.eigh(symmetric)
    clipped = np.maximum(values, floor)
    positive = vectors @ np.diag(clipped) @ vectors.T
    scale = np.sqrt(np.diag(positive))
    correlation = positive / np.outer(scale, scale)
    correlation = np.clip(correlation, -1.0, 1.0)
    np.fill_diagonal(correlation, 1.0)
    return cast(FloatArray, correlation.astype(np.float64))


def _matrix(values: FloatArray) -> list[list[str]]:
    return [[cast(str, _number(item)) for item in row] for row in values]


def _matrix_summary(
    pre_projection: FloatArray, projected: FloatArray
) -> dict[str, object]:
    return {
        "maximum_absolute_adjustment": _number(
            float(np.max(np.abs(projected - pre_projection)))
        ),
        "minimum_eigenvalue_post_projection": _number(
            float(np.min(np.linalg.eigvalsh(projected)))
        ),
        "minimum_eigenvalue_pre_projection": _number(
            float(np.min(np.linalg.eigvalsh(pre_projection)))
        ),
    }


def _implementation_cells(
    spec: Specification,
) -> list[dict[str, object]]:
    mappings = {item.series_id: item for item in spec.implementation_mappings}
    results: list[dict[str, object]] = []
    for index, left in enumerate(spec.series_ids):
        for right in spec.series_ids[index + 1 :]:
            left_map = mappings.get(left)
            right_map = mappings.get(right)
            if left_map is None or right_map is None:
                results.append(
                    {
                        "left": left,
                        "right": right,
                        "shared_instruments": [],
                        "shared_providers": [],
                        "shared_venues": [],
                        "status": "UNAVAILABLE_MAPPING_MISSING",
                    }
                )
                continue
            results.append(
                {
                    "left": left,
                    "mapping_scope": (
                        "CENSUS_PROVIDER_LANE_ONLY"
                        if "CENSUS_PROVIDER_LANE_ONLY"
                        in {left_map.scope, right_map.scope}
                        else "FULL_INSTRUMENT_PROVIDER_VENUE"
                    ),
                    "right": right,
                    "shared_instruments": sorted(
                        set(left_map.instruments) & set(right_map.instruments)
                    ),
                    "shared_providers": sorted(
                        set(left_map.providers) & set(right_map.providers)
                    ),
                    "shared_venues": sorted(
                        set(left_map.venues) & set(right_map.venues)
                    ),
                    "status": (
                        "AVAILABLE_PROVIDER_LANE_CONCENTRATION"
                        if "CENSUS_PROVIDER_LANE_ONLY"
                        in {left_map.scope, right_map.scope}
                        else "AVAILABLE"
                    ),
                    "unassessed_dimensions": (
                        ["INSTRUMENT", "VENUE"]
                        if "CENSUS_PROVIDER_LANE_ONLY"
                        in {left_map.scope, right_map.scope}
                        else []
                    ),
                }
            )
    return results


def _dependence_payload(
    spec: Specification,
    returns: Mapping[str, list[ReturnRow]],
    *,
    evidence_mode: str | None = None,
    series_composition: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object]:
    observed_cells: list[dict[str, object]] = []
    cell_index: dict[tuple[str, str], dict[str, object]] = {}
    for index, left in enumerate(spec.series_ids):
        for right in spec.series_ids[index + 1 :]:
            cell = _observed_cell(
                left, right, returns.get(left), returns.get(right), spec
            )
            if evidence_mode is not None and series_composition is not None:
                cell["evidence_mode"] = evidence_mode
                cell["left_evidence_composition"] = dict(
                    series_composition.get(left, {})
                )
                cell["right_evidence_composition"] = dict(
                    series_composition.get(right, {})
                )
            observed_cells.append(cell)
            cell_index[(left, right)] = cell

    size = len(spec.series_ids)
    prior_matrix = np.eye(size, dtype=np.float64)
    observed_matrix: list[list[str | None]] = [
        ["1" if row == column else None for column in range(size)]
        for row in range(size)
    ]
    spearman_matrix: list[list[str | None]] = [
        ["1" if row == column else None for column in range(size)]
        for row in range(size)
    ]
    horizon_matrices: dict[str, list[list[str | None]]] = {
        str(horizon): [
            ["1" if row == column else None for column in range(size)]
            for row in range(size)
        ]
        for horizon in TRADING_OBSERVATION_HORIZONS
    }
    drawdown_matrices: dict[str, list[list[str | None]]] = {
        regime: [
            ["1" if row == column else None for column in range(size)]
            for row in range(size)
        ]
        for regime in (
            "either_strategy_underwater",
            "both_strategies_underwater",
        )
    }
    prior_index = {(item.left, item.right): item for item in spec.priors}
    posterior_pre = np.eye(size, dtype=np.float64)
    stress_pre = np.eye(size, dtype=np.float64)
    decision_matrix = np.eye(size, dtype=np.float64)
    blend_cells: list[dict[str, object]] = []
    for left_index, left in enumerate(spec.series_ids):
        for right_index in range(left_index + 1, size):
            right = spec.series_ids[right_index]
            key = tuple(sorted((left, right)))
            prior = prior_index[cast(tuple[str, str], key)]
            prior_matrix[left_index, right_index] = prior.value
            prior_matrix[right_index, left_index] = prior.value
            cell = cell_index[(left, right)]
            observed_text = cell["pearson"]
            spearman_text = cell["spearman"]
            observed = (
                None if observed_text is None else float(cast(str, observed_text))
            )
            observed_matrix[left_index][right_index] = cast(str | None, observed_text)
            observed_matrix[right_index][left_index] = cast(str | None, observed_text)
            spearman_matrix[left_index][right_index] = cast(str | None, spearman_text)
            spearman_matrix[right_index][left_index] = cast(str | None, spearman_text)
            for horizon, horizon_result in cast(
                dict[str, dict[str, object]], cell["horizons"]
            ).items():
                correlation_text = cast(str | None, horizon_result["correlation"])
                horizon_matrices[horizon][left_index][right_index] = correlation_text
                horizon_matrices[horizon][right_index][left_index] = correlation_text
            for regime, regime_result in cast(
                dict[str, dict[str, object]], cell["drawdown_regimes"]
            ).items():
                correlation_text = cast(str | None, regime_result["correlation"])
                drawdown_matrices[regime][left_index][right_index] = correlation_text
                drawdown_matrices[regime][right_index][left_index] = correlation_text
            common = cast(dict[str, Any], cell["coverage"])["common_observations"]
            weight = (
                0.0
                if observed is None
                else min(
                    spec.maximum_observed_weight,
                    int(common) / spec.full_observed_weight_observations,
                )
            )
            posterior_value = (
                prior.value
                if observed is None
                else weight * observed + (1.0 - weight) * prior.value
            )
            stress_base = (
                prior.value if observed is None else max(prior.value, observed)
            )
            stress_value = min(spec.stress_cap, stress_base + spec.stress_uplift)
            posterior_pre[left_index, right_index] = posterior_value
            posterior_pre[right_index, left_index] = posterior_value
            stress_pre[left_index, right_index] = stress_value
            stress_pre[right_index, left_index] = stress_value
            decision_value = 1.0 if observed is None else posterior_value
            decision_matrix[left_index, right_index] = decision_value
            decision_matrix[right_index, left_index] = decision_value
            blend_cells.append(
                {
                    "conceptual_prior": _number(prior.value),
                    "conceptual_prior_note": prior.evidence_note,
                    "decision_correlation": _number(decision_value),
                    "decision_status": (
                        "NO_DIVERSIFICATION_CREDIT_MISSING_OBSERVATION"
                        if observed is None
                        else "OBSERVED_SUPPORTED_POSTERIOR"
                    ),
                    "left": left,
                    "observations": common,
                    "observed_correlation": _number(observed),
                    "observed_weight": _number(weight),
                    "posterior_pre_psd": _number(posterior_value),
                    "right": right,
                    "stress_pre_psd": _number(stress_value),
                }
            )

    posterior = _nearest_correlation(posterior_pre, spec.eigenvalue_floor)
    stress = _nearest_correlation(stress_pre, spec.eigenvalue_floor)
    span_index = {
        item.series_id: item.accepted_spans for item in spec.evidence_mode_series
    }
    performance = {
        series_id: _performance_summary(
            returns.get(series_id, []),
            _backtest_observations(
                None
                if series_composition is None
                else series_composition.get(series_id)
            ),
            span_index.get(series_id, ()),
        )
        for series_id in spec.series_ids
    }
    loss = sum(
        item.allocation_weight * item.adverse_loss_fraction
        for item in spec.stress_components
    )
    difference = loss - spec.expected_correlation_one_loss
    if abs(difference) > spec.correlation_one_tolerance:
        raise CorrelationError(
            "correlation-one stress does not reconcile to the declared adverse loss"
        )
    stress_contributions = [
        {
            "allocation_weight": _number(item.allocation_weight),
            "authority": (
                f"portfolio-correlation-spec/{spec.schema_version}:"
                "correlation_one.components"
            ),
            "classification": "CONCEPTUAL_STRESS_BOUND_NOT_EXPECTATION",
            "conservative_loss_fraction": _number(item.adverse_loss_fraction),
            **(
                {"adverse_loss_basis": item.adverse_loss_basis}
                if item.adverse_loss_basis is not None
                else {}
            ),
            "evidence_layer": "CONCEPTUAL_STRESS",
            "loss_contribution": _number(
                item.allocation_weight * item.adverse_loss_fraction
            ),
            "method": "GOVERNED_CONSERVATIVE_BOUND_INPUT",
            "series_id": item.series_id,
        }
        for item in spec.stress_components
    ]
    central_pre = np.eye(size, dtype=np.float64)
    measured_pair_count = 0
    for left_index, left in enumerate(spec.series_ids):
        for right_index in range(left_index + 1, size):
            right = spec.series_ids[right_index]
            observed_text = cell_index[(left, right)]["pearson"]
            prior = prior_index[cast(tuple[str, str], tuple(sorted((left, right))))]
            value = (
                prior.value
                if observed_text is None
                else float(cast(str, observed_text))
            )
            if observed_text is not None:
                measured_pair_count += 1
            central_pre[left_index, right_index] = value
            central_pre[right_index, left_index] = value
    central_matrix = _nearest_correlation(central_pre, spec.eigenvalue_floor)
    component_by_series = {item.series_id: item for item in spec.stress_components}
    central_components: list[dict[str, object]] = []
    central_vector: list[float] = []
    for series_id in spec.series_ids:
        component = component_by_series[series_id]
        summary = performance[series_id]
        maximum_drawdown = summary.get("maximum_drawdown")
        composition = (
            None if series_composition is None else series_composition.get(series_id)
        )
        if maximum_drawdown is None:
            adverse_loss = component.adverse_loss_fraction
            authority = (
                f"portfolio-correlation-spec/{spec.schema_version}:"
                "correlation_one.components"
            )
            evidence_layer = "CONCEPTUAL_STRESS"
            layers_present: list[str] = []
            method = "CONCEPTUAL_PRIOR_NO_ACCEPTED_OBSERVATIONS"
            status = "PRIOR_NO_ACCEPTED_OBSERVATIONS"
        else:
            adverse_loss = abs(float(cast(str, maximum_drawdown)))
            authority = f"{spec.source.artifact_id}:{spec.source.expected_sha256}"
            layers_present = []
            if composition is None:
                evidence_layer = returns[series_id][0].evidence_layer
            else:
                layers_present = [
                    str(item)
                    for item in cast(
                        list[object], composition.get("layers_present", [])
                    )
                ]
                live_layer = str(composition.get("live_evidence_layer"))
                # never a collapsed layer name: a series with backtest rows is the
                # research series kind, and its layers are listed beside it
                evidence_layer = (
                    "LIVE_PLUS_BACKTEST"
                    if evidence_mode == "LIVE_PLUS_BACKTEST"
                    and int(
                        cast(
                            int | str,
                            composition.get("backtest_observations_used", 0),
                        )
                    )
                    > 0
                    else live_layer
                )
            method = "ACCEPTED_PATH_MAXIMUM_DRAWDOWN"
            status = "MEASURED"
        central_vector.append(component.allocation_weight * adverse_loss)
        central_components.append(
            {
                "adverse_loss_fraction": _number(adverse_loss),
                "allocation_weight": _number(component.allocation_weight),
                "authority": authority,
                "evidence_layer": evidence_layer,
                "evidence_layers": layers_present,
                "loss_scale_contribution": _number(
                    component.allocation_weight * adverse_loss
                ),
                "method": method,
                "observed_end": summary.get("observed_end"),
                "observed_start": summary.get("observed_start"),
                "return_observations": summary.get("return_observations"),
                "series_id": series_id,
                "status": status,
            }
        )
    vector = np.asarray(central_vector, dtype=np.float64)
    central_loss_squared = float(vector @ central_matrix @ vector)
    if central_loss_squared < -1e-12:
        raise CorrelationError(
            "central-case loss scale is negative after PSD projection"
        )
    central_loss = math.sqrt(max(0.0, central_loss_squared))
    result: dict[str, object] = {
        "blend_cells": blend_cells,
        "central_case": {
            "classification": (
                "MEASURED_MAX_DRAWDOWN_WITH_GOVERNED_PAIR_PRIORS_PSD_PROJECTED"
            ),
            "components": central_components,
            "dependence_matrix": {
                "input_values": _matrix(central_pre),
                "missing_pair_rule": "GOVERNED_CONCEPTUAL_PRIOR",
                "projection": _matrix_summary(central_pre, central_matrix),
                "source": "OBSERVED_PEARSON_ELSE_GOVERNED_CONCEPTUAL_PRIOR",
                "values": _matrix(central_matrix),
            },
            "governs_readiness": False,
            "loss": _number(central_loss),
            "measured_component_count": sum(
                item["status"] == "MEASURED" for item in central_components
            ),
            "measured_pair_count": measured_pair_count,
            "method": "SQRT_V_TRANSPOSE_CORRELATION_V",
            "prior_pair_count": len(observed_cells) - measured_pair_count,
            "prior_component_count": sum(
                item["status"] == "PRIOR_NO_ACCEPTED_OBSERVATIONS"
                for item in central_components
            ),
            "status": "AVAILABLE_NOT_A_PROBABILITY_FORECAST",
        },
        "correlation_one": {
            "classification": "CONSERVATIVE_STRESS_BOUND_NOT_EXPECTATION",
            "components": stress_contributions,
            **(
                {"current_weights": spec.current_weights}
                if spec.current_weights is not None
                else {}
            ),
            "declared_loss": _number(spec.expected_correlation_one_loss),
            "governs_readiness": True,
            "loss": _number(loss),
            "method": "SUM_WEIGHT_TIMES_GOVERNED_CONSERVATIVE_BOUND_INPUT",
            "reconciliation_difference": _number(difference),
            "status": "AVAILABLE_RECONCILED_SEPARATE_CONSERVATIVE_BOUND",
        },
        "implementation_cells": _implementation_cells(spec),
        "drawdown_matrices": {
            regime: {
                "classification": (
                    "MEASURED_CONDITIONED_ON_PAIR_WEALTH_DRAWDOWN_STATE"
                ),
                "conditioning_rule": (
                    "EITHER_WEALTH_INDEX_BELOW_PRIOR_RUNNING_HWM"
                    if regime == "either_strategy_underwater"
                    else "BOTH_WEALTH_INDICES_BELOW_PRIOR_RUNNING_HWM"
                ),
                "values": values,
            }
            for regime, values in drawdown_matrices.items()
        },
        "horizon_matrices": {
            horizon: {
                "classification": "MEASURED_WEEKDAY_OBSERVATION_WINDOW",
                "values": values,
                "window_observations": int(horizon),
            }
            for horizon, values in horizon_matrices.items()
        },
        "matrices": {
            "conceptual_prior": {
                "classification": "CONCEPTUAL_NOT_MEASURED",
                "values": _matrix(prior_matrix),
            },
            "decision_no_missing_diversification_credit": {
                "classification": "CONSERVATIVE_DECISION_ONLY_NOT_PSD_COVARIANCE_INPUT",
                "values": _matrix(decision_matrix),
            },
            "observed_pearson": {
                "classification": "MEASURED_COMPATIBLE_EXACT_DATE_ONLY",
                "values": observed_matrix,
            },
            "observed_spearman": {
                "classification": "MEASURED_ROBUST_RANK_CHECK",
                "values": spearman_matrix,
            },
            "posterior": {
                "classification": "CONCEPTUAL_OBSERVED_BLEND_PSD_PROJECTED",
                "projection": _matrix_summary(posterior_pre, posterior),
                "values": _matrix(posterior),
            },
            "stress": {
                "classification": "STRESS_ASSUMPTION_PSD_PROJECTED",
                "projection": _matrix_summary(stress_pre, stress),
                "values": _matrix(stress),
            },
        },
        "observed_cells": observed_cells,
        "performance": performance,
        "series_ids": list(spec.series_ids),
    }
    if evidence_mode is not None and series_composition is not None:
        result["evidence_mode"] = evidence_mode
        result["series_composition"] = {
            series_id: dict(series_composition.get(series_id, {}))
            for series_id in spec.series_ids
        }
    return result


def build_correlation(
    spec_path: Path, source_root: Path
) -> tuple[dict[str, object], GenerationManifest, bytes]:
    spec = _load_spec(spec_path)
    source_path = _verify_source(source_root, spec.source)
    returns = _read_returns(source_path, spec.as_of_date, spec.schema_version)
    dependence_modes: dict[str, dict[str, object]] | None = None
    default_dependence: dict[str, object]
    if spec.schema_version == 2:
        mode_returns, compositions = _evidence_mode_returns(spec, returns)
        live_end_dates: dict[str, date] = {}
        for definition in spec.evidence_mode_series:
            live_rows = mode_returns["LIVE_ONLY"].get(definition.series_id, [])
            if not live_rows:
                raise CorrelationError(
                    "schema v2 complete_through requires live observations for every "
                    "declared evidence-mode series"
                )
            live_end_dates[definition.series_id] = live_rows[-1].day
        import portfolio_ended_series

        complete_through = min(
            live_end_dates[series_id]
            for series_id in portfolio_ended_series.bounding_keys(
                {key: (day,) for key, day in live_end_dates.items()}
            )
        )
        dependence_modes = {
            mode: _dependence_payload(
                spec,
                mode_returns[mode],
                evidence_mode=mode,
                series_composition=compositions[mode],
            )
            for mode in ("LIVE_ONLY", "LIVE_PLUS_BACKTEST")
        }
        default_dependence = dependence_modes["LIVE_ONLY"]
    else:
        complete_through = None
        default_dependence = _dependence_payload(spec, returns)
    payload: dict[str, object] = {
        "analytics_schema_version": spec.schema_version,
        "as_of_date": spec.as_of_date.isoformat(),
        "builder_version": BUILDER_VERSION,
        "dependence": default_dependence,
        "policy": {
            "evidence_layer_rule": (
                "EXPLICIT_MODE_DERIVATION_NO_POST_INCEPTION_BACKTEST_FILL"
                if spec.schema_version == 2
                else "PAIRWISE_SAME_LAYER_ONLY"
            ),
            "frequency": "WEEKDAY_OBSERVED_EXACT_DATE_NO_HOLIDAY_INFERENCE",
            "requested_horizons": list(TRADING_OBSERVATION_HORIZONS),
            "minimum_downside_observations": spec.minimum_downside_observations,
            "minimum_observations": spec.minimum_observations,
            "missing_diversification_credit": "ZERO",
            "rolling_window": spec.rolling_window,
            "tail_quantile": _number(spec.tail_quantile),
        },
        "source": {
            "artifact_id": spec.source.artifact_id,
            "sha256": spec.source.expected_sha256,
            "size_bytes": spec.source.expected_size_bytes,
        },
    }
    if dependence_modes is not None:
        if complete_through is None:
            raise CorrelationError("schema v2 complete_through is unavailable")
        payload["complete_through"] = complete_through.isoformat()
        payload["default_evidence_mode"] = "LIVE_ONLY"
        payload["dependence_modes"] = dependence_modes
        cast(dict[str, object], payload["policy"])["evidence_modes"] = [
            "LIVE_ONLY",
            "LIVE_PLUS_BACKTEST",
        ]
        cast(dict[str, object], payload["policy"])["live_authority"] = (
            "LIVE_WINS_ON_AND_AFTER_FIRST_LIVE_OBSERVATION"
        )
    analytics_hash = hashlib.sha256(canonical_json_bytes(payload)).hexdigest()
    result: dict[str, object] = {"analytics_hash": analytics_hash, **payload}
    result_bytes = canonical_json_bytes(result)
    observed_rows = [
        row for series_id in spec.series_ids for row in returns.get(series_id, [])
    ]
    manifest = GenerationManifest.build(
        as_of_date=spec.as_of_date,
        adapter=AdapterIdentity("portfolio-correlation", BUILDER_VERSION),
        coverage=CoverageClaim(
            status=CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY,
            boundary=(
                "All requested pair cells and separately labeled conceptual, posterior, "
                "stress, implementation, and correlation-one views."
            ),
            fact_types=(
                "central-case-loss",
                "conceptual-correlation",
                "correlation-one-stress",
                "implementation-coincidence",
                "observed-correlation",
                "posterior-correlation",
                "rank-dependence",
                "rolling-correlation",
                "stress-correlation",
            ),
            observed_start=min(item.day for item in observed_rows),
            observed_end=(
                complete_through
                if complete_through is not None
                else max(item.day for item in observed_rows)
            ),
        ),
        artifacts=(
            SourceArtifact(
                artifact_id="normalized/correlation.json",
                sha256=hashlib.sha256(result_bytes).hexdigest(),
                size_bytes=len(result_bytes),
                as_of_date=spec.as_of_date,
                schema_name="portfolio-correlation-analysis",
                schema_version=str(spec.schema_version),
            ),
            SourceArtifact.from_path(
                spec_path,
                artifact_id="spec/correlation-spec.json",
                as_of_date=spec.as_of_date,
                schema_name="portfolio-correlation-spec",
                schema_version=str(spec.schema_version),
            ),
            SourceArtifact(
                artifact_id=spec.source.artifact_id,
                sha256=spec.source.expected_sha256,
                size_bytes=spec.source.expected_size_bytes,
                as_of_date=spec.as_of_date,
                schema_name=spec.source.schema_name,
                schema_version=spec.source.schema_version,
            ),
        ),
        verification=VerificationStatus.VERIFIED,
    )
    return result, manifest, result_bytes


def _consumed_producer_identity() -> dict[str, str]:
    """Hash the local code and lock bytes the correlation result consumes."""

    producer_path = Path(__file__).resolve()
    paths = {
        "core_contracts": Path(canonical_json_bytes.__code__.co_filename).resolve(),
        "decimal_text": Path(decimal_text.__code__.co_filename).resolve(),
        "producer": producer_path,
    }
    lock = producer_path.parents[1] / "uv.lock"
    if lock.is_symlink() or not lock.is_file():
        raise CorrelationError("correlation dependency lock is unavailable")
    paths["dependency_lock"] = lock
    return {
        name: hashlib.sha256(path.read_bytes()).hexdigest()
        for name, path in sorted(paths.items())
    }


def _input_key(spec_path: Path, source_root: Path) -> str:
    """Verify requested source bytes before deriving retained-cache identity."""

    spec_bytes = spec_path.read_bytes()
    spec = _load_spec(spec_path)
    # A spec's source digest is only a declaration until its pinned bytes are
    # reopened. This check intentionally precedes an index lookup.
    _verify_source(source_root, spec.source)
    digest = hashlib.sha256()
    digest.update(spec_bytes)
    digest.update(canonical_json_bytes(_consumed_producer_identity()))
    return digest.hexdigest()


def _cache_root(output_root: Path, retained_cache_root: Path | None) -> Path:
    root = retained_cache_root or output_root
    if root.is_symlink():
        raise CorrelationError("retained cache root must not be a symlink")
    return root.resolve()


def _write_new(path: Path, content: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def _verify_candidate(
    candidate: Path, manifest: GenerationManifest, result_bytes: bytes
) -> None:
    if candidate.is_symlink() or not candidate.is_dir():
        raise CorrelationError("candidate must be a regular directory")
    expected = {
        "correlation.json": result_bytes,
        "generation.json": manifest.to_json_bytes(),
    }
    if {item.name for item in candidate.iterdir()} != set(expected):
        raise CorrelationError("candidate file set differs from the contract")
    for name, content in expected.items():
        path = candidate / name
        if path.is_symlink() or path.read_bytes() != content:
            raise CorrelationError(f"candidate {name} differs from the exact build")


def _indexed_generation(
    cache_root: Path, key: str, requested_spec_bytes: bytes
) -> Path | None:
    """Return only a manifest- and result-verified retained candidate.

    An absent generation is a miss; a present but invalid one is refused before
    any build.
    """

    pointer = cache_root / ".correlation-index" / f"{key}.json"
    if pointer.is_symlink() or not pointer.is_file():
        return None
    try:
        index = json.loads(pointer.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if set(index) != {"generation_id", "key", "result_sha256", "result_size_bytes"}:
        return None
    if index.get("key") != key:
        return None
    generation_id = index.get("generation_id")
    if not isinstance(generation_id, str) or not re.fullmatch(
        r"[0-9a-f]{64}", generation_id
    ):
        return None
    root = (cache_root / "candidates").resolve()
    candidate = (root / generation_id).resolve()
    if not candidate.is_relative_to(root):
        return None
    # An absent generation is a miss. Anything present but invalid is refused
    # here, before any numerical work, and is left in place for diagnosis.
    if not os.path.lexists(candidate):
        return None
    result = candidate / "correlation.json"
    manifest_path = candidate / "generation.json"
    if (
        candidate.is_symlink()
        or not candidate.is_dir()
        or result.is_symlink()
        or not result.is_file()
        or manifest_path.is_symlink()
        or not manifest_path.is_file()
    ):
        raise CorrelationError(
            "retained generation differs from the exact build its index records"
        )
    try:
        manifest = GenerationManifest.from_json_bytes(manifest_path.read_bytes())
    except ValueError as exc:
        raise CorrelationError(
            "retained generation.json differs from the exact build its index records"
        ) from exc
    if manifest.generation_id != generation_id:
        raise CorrelationError(
            "retained generation.json differs from the exact build its index records"
        )
    requested_spec = [
        item
        for item in manifest.artifacts
        if item.artifact_id == "spec/correlation-spec.json"
    ]
    if (
        len(requested_spec) != 1
        or requested_spec[0].sha256 != hashlib.sha256(requested_spec_bytes).hexdigest()
        or requested_spec[0].size_bytes != len(requested_spec_bytes)
    ):
        raise CorrelationError(
            "indexed generation is bound to a different requested identity"
        )
    if {item.name for item in candidate.iterdir()} != {
        "correlation.json",
        "generation.json",
    }:
        raise CorrelationError("candidate file set differs from manifest-bound result")
    result_bytes = result.read_bytes()
    declared = next(
        (
            item
            for item in manifest.artifacts
            if item.artifact_id == "normalized/correlation.json"
        ),
        None,
    )
    if (
        declared is None
        or declared.sha256 != hashlib.sha256(result_bytes).hexdigest()
        or declared.size_bytes != len(result_bytes)
        or index["result_sha256"] != declared.sha256
        or index["result_size_bytes"] != declared.size_bytes
    ):
        raise CorrelationError(
            "retained correlation.json differs from the exact build its index records"
        )
    return candidate


def _record_input_key(
    cache_root: Path, key: str, generation_id: str, result_bytes: bytes
) -> None:
    index = cache_root / ".correlation-index"
    index.mkdir(parents=True, exist_ok=True)
    pointer = index / f"{key}.json"
    if pointer.is_symlink():
        raise CorrelationError("correlation index entry is linked")
    record = canonical_json_bytes(
        {
            "generation_id": generation_id,
            "key": key,
            "result_sha256": hashlib.sha256(result_bytes).hexdigest(),
            "result_size_bytes": len(result_bytes),
        }
    )
    if pointer.exists():
        if pointer.read_bytes() != record:
            raise CorrelationError("correlation index identity differs")
        return
    _write_new(pointer, record)


def _stage_candidate(
    candidates: Path, manifest: GenerationManifest, result_bytes: bytes
) -> Path:
    candidates.mkdir(parents=True, exist_ok=True)
    candidate = candidates / manifest.generation_id
    if candidate.exists():
        _verify_candidate(candidate, manifest, result_bytes)
        return candidate
    temporary = Path(tempfile.mkdtemp(prefix=".stage-", dir=candidates))
    try:
        _write_new(temporary / "correlation.json", result_bytes)
        _write_new(temporary / "generation.json", manifest.to_json_bytes())
        rename_directory_with_retry(temporary, candidate)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return candidate


def stage_candidate(
    spec_path: Path,
    source_root: Path,
    output_root: Path,
    *,
    retained_cache_root: Path | None = None,
) -> dict[str, object]:
    if retained_cache_root is not None:
        key = _input_key(spec_path, source_root)
        cache_root = _cache_root(output_root, retained_cache_root)
        cached = _indexed_generation(cache_root, key, spec_path.read_bytes())
        if cached is not None:
            payload = json.loads((cached / "correlation.json").read_text("utf-8"))
            dependence = cast(dict[str, Any], payload["dependence"])
            return {
                "analytics_hash": payload["analytics_hash"],
                "candidate": str(cached),
                "generation_id": cached.name,
                "pair_count": len(cast(list[object], dependence["observed_cells"])),
                "reused": True,
            }
    else:
        cache_root = output_root
    result, manifest, result_bytes = build_correlation(spec_path, source_root)
    if output_root.exists() and output_root.is_symlink():
        raise CorrelationError("output root must not be a symlink")
    candidate = _stage_candidate(cache_root / "candidates", manifest, result_bytes)
    if retained_cache_root is not None:
        _record_input_key(cache_root, key, manifest.generation_id, result_bytes)
    dependence = cast(dict[str, Any], result["dependence"])
    staged: dict[str, object] = {
        "analytics_hash": result["analytics_hash"],
        "candidate": str(candidate),
        "generation_id": manifest.generation_id,
        "pair_count": len(cast(list[object], dependence["observed_cells"])),
    }
    if retained_cache_root is not None:
        staged["reused"] = False
    return staged


def _publish_candidate(
    candidate: Path,
    output_root: Path,
    manifest: GenerationManifest,
    result_bytes: bytes,
) -> CurrentPointer:
    _verify_candidate(candidate, manifest, result_bytes)
    generations = output_root.resolve() / "generations"
    generations.mkdir(parents=True, exist_ok=True)
    destination = generations / manifest.generation_id
    if destination.exists():
        _verify_candidate(destination, manifest, result_bytes)
    else:
        temporary = Path(tempfile.mkdtemp(prefix=".publish-", dir=generations))
        try:
            _write_new(temporary / "correlation.json", result_bytes)
            _write_new(temporary / "generation.json", manifest.to_json_bytes())
            rename_directory_with_retry(temporary, destination)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return publish_generation(output_root, manifest.generation_id)


def publish(
    spec_path: Path,
    source_root: Path,
    output_root: Path,
    *,
    retained_cache_root: Path | None = None,
) -> dict[str, object]:
    if retained_cache_root is not None:
        key = _input_key(spec_path, source_root)
        cache_root = _cache_root(output_root, retained_cache_root)
        cached = _indexed_generation(cache_root, key, spec_path.read_bytes())
        if cached is not None:
            manifest = GenerationManifest.from_json_bytes(
                (cached / "generation.json").read_bytes()
            )
            result_bytes = (cached / "correlation.json").read_bytes()
            payload = json.loads(result_bytes.decode("utf-8"))
            pointer = _publish_candidate(cached, output_root, manifest, result_bytes)
            dependence = cast(dict[str, Any], payload["dependence"])
            return {
                "analytics_hash": payload["analytics_hash"],
                "generation_id": manifest.generation_id,
                "pair_count": len(cast(list[object], dependence["observed_cells"])),
                "publication_state": pointer.state.value,
                "reused": True,
            }
    else:
        cache_root = output_root
    result, manifest, result_bytes = build_correlation(spec_path, source_root)
    if output_root.exists() and output_root.is_symlink():
        raise CorrelationError("output root must not be a symlink")
    candidate = (
        cache_root.resolve() / "candidates" / manifest.generation_id
        if retained_cache_root is None
        else _stage_candidate(cache_root / "candidates", manifest, result_bytes)
    )
    pointer = _publish_candidate(candidate, output_root, manifest, result_bytes)
    if retained_cache_root is not None:
        _record_input_key(cache_root, key, manifest.generation_id, result_bytes)
    dependence = cast(dict[str, Any], result["dependence"])
    published: dict[str, object] = {
        "analytics_hash": result["analytics_hash"],
        "generation_id": manifest.generation_id,
        "pair_count": len(cast(list[object], dependence["observed_cells"])),
        "publication_state": pointer.state.value,
    }
    if retained_cache_root is not None:
        published["reused"] = False
    return published


def _summary(spec_path: Path, source_root: Path) -> dict[str, object]:
    result, manifest, _content = build_correlation(spec_path, source_root)
    dependence = cast(dict[str, Any], result["dependence"])
    cells = cast(list[dict[str, object]], dependence["observed_cells"])
    return {
        "analytics_hash": result["analytics_hash"],
        "available_pair_count": sum(item["status"] == "AVAILABLE" for item in cells),
        "generation_id": manifest.generation_id,
        "pair_count": len(cells),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("build", "stage", "publish"):
        item = subparsers.add_parser(command)
        item.add_argument("--spec", required=True, type=Path)
        item.add_argument("--source-root", required=True, type=Path)
        if command != "build":
            item.add_argument("--output-root", required=True, type=Path)
            item.add_argument("--retained-cache-root", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    refused = check_entry_interpreter(
        "the correlation analytics", "portfolio-correlation"
    )
    if refused is not None:
        return refused
    if args.command == "build":
        result = _summary(args.spec, args.source_root)
    elif args.command == "stage":
        result = stage_candidate(
            args.spec,
            args.source_root,
            args.output_root,
            retained_cache_root=args.retained_cache_root,
        )
    else:
        result = publish(
            args.spec,
            args.source_root,
            args.output_root,
            retained_cache_root=args.retained_cache_root,
        )
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
