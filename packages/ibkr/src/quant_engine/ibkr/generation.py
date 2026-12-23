"""Deterministic stage-only IBKR generation builder."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
import dataclasses
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any, Final

from quant_engine.core import (
    AdapterIdentity,
    CoverageClaim,
    CoverageStatus,
    GenerationConflictError,
    GenerationManifest,
    PublicationRejectedError,
    SourceArtifact,
    VerificationStatus,
    hash_file,
    publish_generation,
    read_current,
    stage_generation,
)
from quant_engine.core.contracts import canonical_json_bytes
from quant_engine.ibkr.flex import (
    FlexDailyStatement,
    FlexTransfer,
    FlexValidationError,
    parse_flex_file,
)
from quant_engine.ibkr.tws import (
    TwsSnapshot,
    load_tws_snapshot,
    reconcile_tws_snapshot,
)
from quant_engine.portfolio_ledger import (
    CorporateAction,
    MappingStatus,
    ObservedAmount,
    decimal_text,
)


SPEC_SCHEMA_VERSION = 3
# Spec schema 4 is Flex-only: Flex is the sole data authority and a TWS snapshot is
# refused. Its catalog (schema 9) carries no tws_* records, check, or coverage.
FLEX_ONLY_SPEC_SCHEMA_VERSION = 4
_DECLARING_SPEC_VERSIONS = frozenset(
    {SPEC_SCHEMA_VERSION, FLEX_ONLY_SPEC_SCHEMA_VERSION}
)
CATALOG_SCHEMA_VERSION = 8
FLEX_ONLY_CATALOG_SCHEMA_VERSION = 9
ADAPTER_VERSION = "0.5.0"
_CHANGE_IN_NAV_SOURCE_PRECISION = Decimal("0.01")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_SOURCE_ROLES = {
    "PRIMARY_FLEX_ACTIVITY",
    "REFRESH_FLEX_ACTIVITY",
    "SECONDARY_RECONCILIATION",
    "SCHEMA_REFERENCE",
    "RENDERED_REFERENCE",
    "BINARY_REFERENCE",
    "TWS_CURRENT_SNAPSHOT",
}
_ACTIVITY_FLEX_SCHEMA_NAME = "activity-flex"
_ACTIVITY_FLEX_ROLES = frozenset({"PRIMARY_FLEX_ACTIVITY", "REFRESH_FLEX_ACTIVITY"})
_EXTERNAL_FLOW_TYPES = {"Deposits/Withdrawals"}


class IbkrGenerationError(ValueError):
    """An IBKR source, mapping, or generation contract failed closed."""


def _strict(value: Mapping[str, Any], keys: set[str], name: str) -> None:
    if set(value) != keys:
        raise IbkrGenerationError(
            f"{name} keys differ: missing={sorted(keys - set(value))}, "
            f"unexpected={sorted(set(value) - keys)}"
        )


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise IbkrGenerationError(f"{name} must be an object")
    return value


def _objects(value: object, name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise IbkrGenerationError(f"{name} must be a list")
    return [_object(item, f"{name}[]") for item in value]


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise IbkrGenerationError(f"{name} must be nonempty text")
    return value.strip()


def _identifier(value: object, name: str) -> str:
    parsed = _text(value, name)
    if _IDENTIFIER.fullmatch(parsed) is None:
        raise IbkrGenerationError(f"{name} is not a portable identifier")
    return parsed


def _date(value: object, name: str) -> date:
    raw = _text(value, name)
    try:
        parsed = date.fromisoformat(raw)
    except ValueError as exc:
        raise IbkrGenerationError(f"{name} must be an ISO date") from exc
    if parsed.isoformat() != raw:
        raise IbkrGenerationError(f"{name} must be a canonical ISO date")
    return parsed


def _integer(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise IbkrGenerationError(f"{name} must be an integer")
    return value


def _sha256(value: object, name: str) -> str:
    parsed = _text(value, name)
    if _SHA256.fullmatch(parsed) is None:
        raise IbkrGenerationError(f"{name} must be lower-case SHA-256")
    return parsed


def _relative(value: object, name: str) -> str:
    raw = _text(value, name)
    path = PurePosixPath(raw)
    if (
        path.is_absolute()
        or "\\" in raw
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise IbkrGenerationError(f"{name} must be a portable relative path")
    return raw


def _root(value: object, name: str) -> Path:
    path = Path(_text(value, name))
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise IbkrGenerationError(f"{name} must be a real absolute directory")
    return path


def _record_id(prefix: str, payload: Mapping[str, Any]) -> str:
    return f"{prefix}-{hashlib.sha256(canonical_json_bytes(payload)).hexdigest()[:24]}"


def _optional_decimal_text(value: Decimal | None) -> str | None:
    return decimal_text(value) if value is not None else None


def _optional_sha256_text(value: str | None) -> str | None:
    return hashlib.sha256(value.encode()).hexdigest() if value is not None else None


def _security_id(conid: str) -> str:
    return f"security-ibkr-{hashlib.sha256(conid.encode()).hexdigest()[:24]}"


def _parse_zero_activity(
    value: object,
) -> list[dict[str, str]]:
    if value is None:
        return []
    entries = _objects(value, "declared_zero_activity_accounts")
    parsed: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in entries:
        _strict(
            item,
            {"raw_account_id", "internal_account_id", "provenance"},
            "declared_zero_activity_account",
        )
        raw_id = _text(item["raw_account_id"], "zero_activity.raw_account_id")
        internal_id = _identifier(
            item["internal_account_id"], "zero_activity.internal_account_id"
        )
        provenance = _text(item["provenance"], "zero_activity.provenance")
        if raw_id in seen:
            raise IbkrGenerationError(
                "declared zero-activity raw account must be unique"
            )
        seen.add(raw_id)
        parsed.append(
            {
                "raw_account_id": raw_id,
                "internal_account_id": internal_id,
                "provenance": provenance,
            }
        )
    return parsed


# The gap classes an owner ruling may place outside the strategy perimeter: an account
# the Flex query never returns (snapshot-only topology and its unmapped TWS values) and a
# missing weekday statement window. A declared-zero-activity abuse atom, or any other gap,
# is evidence against the declaration and is never excluded by this list.
_GENERAL_EXCLUSION_GAP_CLASSES = (
    "account_topology:snapshot_only:",
    "unmapped_tws_value:",
    "missing weekday statement for account-",
)


def _parse_general_exclusions(value: object) -> dict[str, str]:
    """Gaps the owner ruled GENERAL history: outside the strategy perimeter.

    An exact gap atom (never a pattern) and the ruling it rests on. The atom names
    only hashed or internal ids, so the declaration carries no provider account id.
    """

    if value is None:
        return {}
    parsed: dict[str, str] = {}
    for item in _objects(value, "declared_general_exclusions"):
        _strict(item, {"gap", "provenance"}, "declared_general_exclusion")
        gap = _text(item["gap"], "general_exclusion.gap")
        if not gap.startswith(_GENERAL_EXCLUSION_GAP_CLASSES):
            raise IbkrGenerationError(
                "declared general exclusion is not an authorized gap class"
            )
        provenance = _text(item["provenance"], "general_exclusion.provenance")
        if gap in parsed:
            raise IbkrGenerationError("declared general exclusion gap must be unique")
        parsed[gap] = provenance
    return parsed


_OVERLAP_FAMILY_CASH: Final = "CASH_REPORT_PERIOD_AGGREGATES"
_OVERLAP_FAMILY_ACCRUAL: Final = "INTEREST_ACCRUAL_DAY"
# a currency row the accepted history carries only for its month/year-to-date broker interest
# (every other figure zero or absent): a one-day pull does not list it at all
_OVERLAP_FAMILY_AGGREGATES_ROW: Final = "CASH_REPORT_AGGREGATES_ONLY_ROW"
_CASH_REPORT_VALUE_FIELDS: Final = (
    "starting_cash",
    "ending_cash",
    "ending_settled_cash",
    "ending_cash_sec",
    "ending_cash_com",
    "ending_settled_cash_sec",
    "ending_settled_cash_com",
    "broker_interest",
    "broker_interest_sec",
    "broker_interest_com",
)
_OVERLAP_KEYS: Final = {
    "raw_account_id",
    "report_date",
    "family",
    "currency",
    "level_of_detail",
    "history",
    "refresh",
    "reason",
}


def _overlap_decimal(value: object, name: str) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise IbkrGenerationError(f"{name} must be decimal text or null")
    try:
        parsed = Decimal(value)
    except ArithmeticError as exc:
        raise IbkrGenerationError(f"{name} is not a decimal") from exc
    if not parsed.is_finite():
        raise IbkrGenerationError(f"{name} is not finite")
    return parsed


def _overlap_values(family: str, value: object, name: str) -> Any:
    """The comparable value of one side of an equivalence (decimals, never text)."""

    if family == _OVERLAP_FAMILY_AGGREGATES_ROW and name.endswith(".refresh"):
        if value is not None:
            raise IbkrGenerationError("an aggregates-only row has no refresh value")
        return None
    if family in {_OVERLAP_FAMILY_CASH, _OVERLAP_FAMILY_AGGREGATES_ROW}:
        item = _object(value, name)
        _strict(item, {"broker_interest_mtd", "broker_interest_ytd"}, name)
        return (
            _overlap_decimal(item["broker_interest_mtd"], f"{name}.mtd"),
            _overlap_decimal(item["broker_interest_ytd"], f"{name}.ytd"),
        )
    rows = []
    for row in _objects(value, name):
        _strict(row, {"currency", "interest_accrued", "accrual_reversal"}, name)
        rows.append(
            (
                _text(row["currency"], f"{name}.currency"),
                _overlap_decimal(row["interest_accrued"], f"{name}.accrued"),
                _overlap_decimal(row["accrual_reversal"], f"{name}.reversal"),
            )
        )
    return tuple(sorted(rows, key=lambda item: item[0]))


def _parse_overlap_equivalences(
    value: object,
) -> dict[tuple[str, date], list[dict[str, Any]]]:
    """Governed, exact overlap equivalences: (account, day, family, row) with both sides' values.

    A Flex refresh that overlaps accepted history must be identical, except where this list names
    the exact difference (and the accepted history wins).  Nothing here relaxes the rule for any
    unlisted difference; an interest-accrual entry must have an identical net on both sides.
    """

    if value is None:
        return {}
    index: dict[tuple[str, date], list[dict[str, Any]]] = {}
    seen: set[tuple[str, date, str, str, str]] = set()
    for item in _objects(value, "declared_overlap_equivalences"):
        _strict(item, _OVERLAP_KEYS, "declared_overlap_equivalence")
        family = _text(item["family"], "overlap.family")
        if family not in {
            _OVERLAP_FAMILY_CASH,
            _OVERLAP_FAMILY_ACCRUAL,
            _OVERLAP_FAMILY_AGGREGATES_ROW,
        }:
            raise IbkrGenerationError("overlap equivalence family is unsupported")
        account = _text(item["raw_account_id"], "overlap.raw_account_id")
        day = _date(item["report_date"], "overlap.report_date")
        currency = str(item["currency"])
        level = str(item["level_of_detail"])
        identity = (account, day, family, currency, level)
        if identity in seen:
            raise IbkrGenerationError("overlap equivalence is listed twice")
        seen.add(identity)
        history = _overlap_values(family, item["history"], "overlap.history")
        refresh = _overlap_values(family, item["refresh"], "overlap.refresh")
        if family == _OVERLAP_FAMILY_ACCRUAL:
            net = {
                (row[0], (row[1] or Decimal(0)) + (row[2] or Decimal(0)))
                for row in history
            }
            if net != {
                (row[0], (row[1] or Decimal(0)) + (row[2] or Decimal(0)))
                for row in refresh
            } or any(None in row[1:] for row in (*history, *refresh)):
                raise IbkrGenerationError(
                    "an interest accrual equivalence needs an identical net on both sides"
                )
        _text(item["reason"], "overlap.reason")
        index.setdefault((account, day), []).append(
            {
                "family": family,
                "currency": currency,
                "level": level,
                "history": history,
                "refresh": refresh,
                "used": False,
            }
        )
    return index


def _overlap_differences(
    prior: FlexDailyStatement, statement: FlexDailyStatement
) -> list[dict[str, Any]]:
    """Every difference between an accepted statement and an overlapping refresh, or a refusal.

    Only two difference families are derivable (everything else refuses): period-to-date broker
    interest on cash-report rows, and interest-accrual rows whose gross split differs while the
    net (accrued plus reversal) is identical.
    """

    def cash_key(row: Any) -> tuple[str, str, date, date]:
        return (row.currency, row.level_of_detail, row.from_date, row.to_date)

    def aggregates_only(row: Any) -> bool:
        return all(
            getattr(row, name) in (None, Decimal(0))
            for name in _CASH_REPORT_VALUE_FIELDS
        )

    new_cash_keys = {cash_key(row) for row in statement.cash_reports}
    dropped = {
        cash_key(row)
        for row in prior.cash_reports
        if cash_key(row) not in new_cash_keys and aggregates_only(row)
    }

    def neutral(item: FlexDailyStatement) -> FlexDailyStatement:
        return dataclasses.replace(
            item,
            cash_reports=tuple(
                sorted(
                    (
                        dataclasses.replace(
                            row, broker_interest_mtd=None, broker_interest_ytd=None
                        )
                        for row in item.cash_reports
                        if cash_key(row) not in dropped
                    ),
                    key=cash_key,
                )
            ),
            interest_accruals=(),
        )

    conflict = IbkrGenerationError(
        "Flex refresh conflicts with accepted overlapping history"
    )
    if not _statements_equal(neutral(prior), neutral(statement)):
        raise conflict
    differences: list[dict[str, Any]] = []
    for key in sorted(dropped):
        row = next(r for r in prior.cash_reports if cash_key(r) == key)
        differences.append(
            {
                "family": _OVERLAP_FAMILY_AGGREGATES_ROW,
                "currency": key[0],
                "level": key[1],
                "history": (row.broker_interest_mtd, row.broker_interest_ytd),
                "refresh": None,
            }
        )
    cash_prior = {
        cash_key(r): r for r in prior.cash_reports if cash_key(r) not in dropped
    }
    cash_new = {cash_key(r): r for r in statement.cash_reports}
    if (
        len(cash_prior) != len(prior.cash_reports) - len(dropped)
        or len(cash_new) != len(statement.cash_reports)
        or cash_prior.keys() != cash_new.keys()
    ):
        raise conflict
    for key in sorted(cash_prior, key=lambda k: (k[0], k[1], k[2], k[3])):
        left, right = cash_prior[key], cash_new[key]
        sides = (
            (left.broker_interest_mtd, left.broker_interest_ytd),
            (right.broker_interest_mtd, right.broker_interest_ytd),
        )
        if sides[0] != sides[1]:
            if sides[1] != (None, None):
                # the one-day pull omits the period aggregates; a refresh that states a different
                # value is a correction, not an omission
                raise conflict
            differences.append(
                {
                    "family": _OVERLAP_FAMILY_CASH,
                    "currency": key[0],
                    "level": key[1],
                    "history": sides[0],
                    "refresh": sides[1],
                }
            )
    if Counter(prior.interest_accruals) != Counter(statement.interest_accruals):
        accrual_prior = {
            (r.currency, r.from_date, r.to_date): r for r in prior.interest_accruals
        }
        accrual_new = {
            (r.currency, r.from_date, r.to_date): r for r in statement.interest_accruals
        }
        if (
            len(accrual_prior) != len(prior.interest_accruals)
            or len(accrual_new) != len(statement.interest_accruals)
            or accrual_prior.keys() != accrual_new.keys()
        ):
            raise conflict
        history_rows: list[tuple[str, Decimal | None, Decimal | None]] = []
        refresh_rows: list[tuple[str, Decimal | None, Decimal | None]] = []
        for accrual_key in sorted(accrual_prior):
            old_row, new_row = accrual_prior[accrual_key], accrual_new[accrual_key]
            if old_row == new_row:
                continue
            others_equal = all(
                getattr(old_row, field.name) == getattr(new_row, field.name)
                for field in dataclasses.fields(old_row)
                if field.name not in {"interest_accrued", "accrual_reversal"}
            )
            values = (
                old_row.interest_accrued,
                old_row.accrual_reversal,
                new_row.interest_accrued,
                new_row.accrual_reversal,
            )
            if not others_equal or any(value is None for value in values):
                raise conflict
            assert values[0] is not None and values[1] is not None
            assert values[2] is not None and values[3] is not None
            if values[0] + values[1] != values[2] + values[3]:
                raise conflict  # the net differs: a real difference, never an equivalence
            history_rows.append((accrual_key[0], values[0], values[1]))
            refresh_rows.append((accrual_key[0], values[2], values[3]))
        differences.append(
            {
                "family": _OVERLAP_FAMILY_ACCRUAL,
                "currency": "",
                "level": "",
                "history": tuple(history_rows),
                "refresh": tuple(refresh_rows),
            }
        )
    return differences


def _overlap_entry(
    account: str, day: date, difference: Mapping[str, Any], reason: str
) -> dict[str, Any]:
    """The canonical spec entry for one derived difference (the generator's output form)."""

    def decimal_text(value: Decimal | None) -> str | None:
        return None if value is None else format(value, "f")

    if difference["family"] in {_OVERLAP_FAMILY_CASH, _OVERLAP_FAMILY_AGGREGATES_ROW}:
        history: Any = {
            "broker_interest_mtd": decimal_text(difference["history"][0]),
            "broker_interest_ytd": decimal_text(difference["history"][1]),
        }
        refresh: Any = (
            None
            if difference["refresh"] is None
            else {
                "broker_interest_mtd": decimal_text(difference["refresh"][0]),
                "broker_interest_ytd": decimal_text(difference["refresh"][1]),
            }
        )
    else:
        history = [
            {
                "currency": row[0],
                "interest_accrued": decimal_text(row[1]),
                "accrual_reversal": decimal_text(row[2]),
            }
            for row in difference["history"]
        ]
        refresh = [
            {
                "currency": row[0],
                "interest_accrued": decimal_text(row[1]),
                "accrual_reversal": decimal_text(row[2]),
            }
            for row in difference["refresh"]
        ]
    return {
        "raw_account_id": account,
        "report_date": day.isoformat(),
        "family": difference["family"],
        "currency": difference["currency"],
        "level_of_detail": difference["level"],
        "history": history,
        "refresh": refresh,
        "reason": reason,
    }


def _load_spec(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IbkrGenerationError("IBKR spec is not valid UTF-8 JSON") from exc
    spec = _object(value, "spec")
    schema_version = _integer(spec["schema_version"], "schema_version")
    if schema_version not in {1, 2, *_DECLARING_SPEC_VERSIONS}:
        raise IbkrGenerationError("IBKR spec schema version is unsupported")
    expected_keys = {
        "as_of_date",
        "baseline",
        "minimum_crosswalk_overlap",
        "roots",
        "schema_version",
        "sources",
    }
    if schema_version in _DECLARING_SPEC_VERSIONS:
        expected_keys.add("declared_zero_activity_accounts")
        if "declared_general_exclusions" in spec:
            expected_keys.add("declared_general_exclusions")
        if "declared_overlap_equivalences" in spec:
            expected_keys.add("declared_overlap_equivalences")
        if "declared_non_trading_days" in spec:
            expected_keys.add("declared_non_trading_days")
    _strict(spec, expected_keys, "spec")
    minimum = _integer(spec["minimum_crosswalk_overlap"], "minimum_crosswalk_overlap")
    if minimum < 2:
        raise IbkrGenerationError("minimum_crosswalk_overlap must be at least 2")
    if schema_version in _DECLARING_SPEC_VERSIONS:
        _parse_zero_activity(spec.get("declared_zero_activity_accounts"))
        _parse_general_exclusions(spec.get("declared_general_exclusions"))
        _parse_overlap_equivalences(spec.get("declared_overlap_equivalences"))
        _parse_non_trading_days(spec.get("declared_non_trading_days"))
    return spec


def _roots(value: object) -> dict[str, Path]:
    roots = _object(value, "roots")
    if not roots:
        raise IbkrGenerationError("roots must not be empty")
    return {
        _identifier(key, "root_id"): _root(item, f"roots.{key}")
        for key, item in roots.items()
    }


def _source_path(root: Path, relative: str) -> Path:
    path = root.joinpath(*PurePosixPath(relative).parts)
    if path.is_symlink() or not path.is_file():
        raise IbkrGenerationError("configured source is missing or linked")
    try:
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
    except ValueError as exc:
        raise IbkrGenerationError("configured source escapes its root") from exc
    return path


def _sources(
    value: object,
    roots: Mapping[str, Path],
    generation_as_of: date,
    spec_schema_version: int,
) -> tuple[list[tuple[str, str, Path]], tuple[SourceArtifact, ...]]:
    values = _objects(value, "sources")
    if spec_schema_version == 1 and len(values) != 26:
        raise IbkrGenerationError("the accepted legacy inventory requires 26 sources")
    if spec_schema_version == SPEC_SCHEMA_VERSION and len(values) < 28:
        raise IbkrGenerationError(
            "the refreshed inventory requires legacy, Flex refresh, and TWS evidence"
        )
    if spec_schema_version == FLEX_ONLY_SPEC_SCHEMA_VERSION and len(values) < 27:
        raise IbkrGenerationError(
            "the Flex-only inventory requires legacy and Flex refresh evidence"
        )
    resolved: list[tuple[str, str, Path]] = []
    artifacts: list[SourceArtifact] = []
    identifiers: set[str] = set()
    for item in values:
        _strict(
            item,
            {
                "artifact_id",
                "as_of_date",
                "expected_sha256",
                "expected_size_bytes",
                "relative_path",
                "role",
                "root_id",
                "schema_name",
                "schema_version",
            },
            "source",
        )
        artifact_id = _relative(item["artifact_id"], "source.artifact_id")
        if artifact_id in identifiers:
            raise IbkrGenerationError("source artifact IDs must be unique")
        identifiers.add(artifact_id)
        role = _text(item["role"], "source.role")
        if role not in _SOURCE_ROLES:
            raise IbkrGenerationError("source role is unsupported")
        root_id = _identifier(item["root_id"], "source.root_id")
        if root_id not in roots:
            raise IbkrGenerationError("source root is unknown")
        relative = _relative(item["relative_path"], "source.relative_path")
        path = _source_path(roots[root_id], relative)
        actual_hash, actual_size = hash_file(path)
        if actual_hash != _sha256(item["expected_sha256"], "source.expected_sha256"):
            raise IbkrGenerationError("source hash differs")
        if actual_size != _integer(
            item["expected_size_bytes"], "source.expected_size_bytes"
        ):
            raise IbkrGenerationError("source size differs")
        source_as_of = _date(item["as_of_date"], "source.as_of_date")
        if source_as_of > generation_as_of:
            raise IbkrGenerationError("source is newer than generation")
        schema_name = _text(item["schema_name"], "source.schema_name")
        if (role in _ACTIVITY_FLEX_ROLES) != (
            schema_name == _ACTIVITY_FLEX_SCHEMA_NAME
        ):
            raise IbkrGenerationError("source schema is invalid for role")
        artifacts.append(
            SourceArtifact(
                artifact_id=artifact_id,
                sha256=actual_hash,
                size_bytes=actual_size,
                as_of_date=source_as_of,
                schema_name=schema_name,
                schema_version=_text(item["schema_version"], "source.schema_version"),
            )
        )
        resolved.append((artifact_id, role, path))
    primary = [item for item in resolved if item[1] == "PRIMARY_FLEX_ACTIVITY"]
    if len(primary) != 8 or any(
        path.suffix.lower() != ".xml" for _, _, path in primary
    ):
        raise IbkrGenerationError("exactly eight primary Flex XML inputs are required")
    refresh = [item for item in resolved if item[1] == "REFRESH_FLEX_ACTIVITY"]
    snapshots = [item for item in resolved if item[1] == "TWS_CURRENT_SNAPSHOT"]
    if spec_schema_version == 1:
        if refresh or snapshots:
            raise IbkrGenerationError(
                "legacy spec cannot include current provider evidence"
            )
    elif spec_schema_version == FLEX_ONLY_SPEC_SCHEMA_VERSION:
        if (
            not refresh
            or any(item[2].suffix.lower() != ".xml" for item in refresh)
            or snapshots
        ):
            raise IbkrGenerationError(
                "Flex-only spec requires at least one Flex refresh and no TWS snapshot"
            )
    elif (
        not refresh
        or any(item[2].suffix.lower() != ".xml" for item in refresh)
        or len(snapshots) != 1
        or snapshots[0][2].suffix.lower() != ".json"
    ):
        raise IbkrGenerationError(
            "refreshed spec requires at least one Flex refresh and one TWS snapshot"
        )
    return resolved, tuple(artifacts)


def _baseline(value: object) -> tuple[dict[str, Any], SourceArtifact]:
    ref = _object(value, "baseline")
    _strict(ref, {"catalog_sha256", "generation_id", "root"}, "baseline")
    root = _root(ref["root"], "baseline.root")
    generation_id = _sha256(ref["generation_id"], "baseline.generation_id")
    pointer = read_current(root)
    if pointer.generation_id != generation_id:
        raise IbkrGenerationError("configured baseline is not current authority")
    path = root / "generations" / generation_id / "portfolio-baseline.json"
    actual_hash, size = hash_file(path)
    expected_hash = _sha256(ref["catalog_sha256"], "baseline.catalog_sha256")
    if actual_hash != expected_hash:
        raise IbkrGenerationError("baseline catalog hash differs")
    try:
        catalog = _object(
            json.loads(path.read_text(encoding="utf-8")), "baseline.catalog"
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise IbkrGenerationError("baseline catalog is invalid") from exc
    return catalog, SourceArtifact(
        artifact_id="authority/portfolio-baseline.json",
        sha256=actual_hash,
        size_bytes=size,
        as_of_date=_date(catalog.get("as_of_date"), "baseline.as_of_date"),
        schema_name="portfolio-baseline-catalog",
        schema_version=str(catalog.get("baseline_schema_version", "unknown")),
    )


def _statements_equal(left: FlexDailyStatement, right: FlexDailyStatement) -> bool:
    return (
        left.raw_account_id == right.raw_account_id
        and left.report_date == right.report_date
        and left.base_currency == right.base_currency
        and left.nav == right.nav
        and left.change_in_nav_ending_value == right.change_in_nav_ending_value
        and left.change_in_nav_accounting_date == right.change_in_nav_accounting_date
        and left.change_in_nav_starting_value == right.change_in_nav_starting_value
        and (
            left.change_in_nav_deposits_withdrawals
            == right.change_in_nav_deposits_withdrawals
        )
        and left.change_in_nav_asset_transfers == right.change_in_nav_asset_transfers
        and (
            left.change_in_nav_internal_cash_transfers
            == right.change_in_nav_internal_cash_transfers
        )
        and left.change_in_nav_mtm == right.change_in_nav_mtm
        and left.change_in_nav_components == right.change_in_nav_components
        and left.cash_reports == right.cash_reports
        and left.interest_accruals == right.interest_accruals
        and (
            left.interest_accruals_section_present
            == right.interest_accruals_section_present
        )
        and left.open_positions_section_present == right.open_positions_section_present
        and left.open_position_rows_total == right.open_position_rows_total
        and (left.open_position_rows_suspect == right.open_position_rows_suspect)
        and left.nav_holdings_nonzero == right.nav_holdings_nonzero
        and left.nav_holdings_complete == right.nav_holdings_complete
        and left.nav_interest_nonzero == right.nav_interest_nonzero
        and left.nav_interest_stated == right.nav_interest_stated
        and left.tier_interest == right.tier_interest
        and left.nav_cash == right.nav_cash
        and left.nav_broker_cash_component == right.nav_broker_cash_component
        and left.nav_interest_accruals == right.nav_interest_accruals
        and (
            left.nav_broker_interest_accruals_component
            == right.nav_broker_interest_accruals_component
        )
        and (
            left.nav_margin_financing_charge_accruals
            == right.nav_margin_financing_charge_accruals
        )
        and Counter(left.positions) == Counter(right.positions)
        and Counter(left.trades) == Counter(right.trades)
        and Counter(left.cash_transactions) == Counter(right.cash_transactions)
        and Counter(left.transfers) == Counter(right.transfers)
        and Counter(left.corporate_actions) == Counter(right.corporate_actions)
        and Counter(left.rates) == Counter(right.rates)
    )


_OVERLAP_REASON: Final = "one-day Flex pull omits month/year-to-date broker interest"


def _statements(
    sources: Sequence[tuple[str, str, Path]],
    equivalences: Mapping[tuple[str, date], list[dict[str, Any]]] | None = None,
    collect: list[dict[str, Any]] | None = None,
) -> tuple[list[FlexDailyStatement], frozenset[str], int]:
    """Merge the Flex statements; an overlapping refresh must equal the accepted history.

    ``equivalences`` (governed, exact) names the only differences an overlap may carry; the
    accepted history wins.  ``collect`` (the generator) records the derivable differences instead
    of requiring them to be listed.
    """

    equivalences = equivalences or {}
    statements: dict[tuple[str, date], FlexDailyStatement] = {}
    refresh_accounts: set[str] = set()
    overlap_count = 0
    overlapped: set[tuple[str, date]] = set()
    ordered_roles = ("PRIMARY_FLEX_ACTIVITY", "REFRESH_FLEX_ACTIVITY")
    for accepted_role in ordered_roles:
        for artifact_id, role, path in sources:
            if role != accepted_role:
                continue
            try:
                document = parse_flex_file(path, artifact_id=artifact_id)
            except FlexValidationError as exc:
                raise IbkrGenerationError(str(exc)) from exc
            for statement in document.statements:
                key = (statement.raw_account_id, statement.report_date)
                prior = statements.get(key)
                if prior is not None:
                    if accepted_role != "REFRESH_FLEX_ACTIVITY":
                        raise IbkrGenerationError(
                            "duplicate account/date FlexStatement"
                        )
                    overlapped.add(key)
                    if _statements_equal(prior, statement):
                        overlap_count += 1
                        statements[key] = statement
                    else:
                        differences = _overlap_differences(prior, statement)
                        if not differences:
                            # unequal yet no derivable difference (row order only): refused as
                            # before, no listing can name it
                            raise IbkrGenerationError(
                                "Flex refresh conflicts with accepted overlapping history"
                            )
                        if collect is not None:
                            for difference in differences:
                                collect.append({"key": key, "difference": difference})
                        else:
                            listed = equivalences.get(key, [])
                            for difference in differences:
                                match = next(
                                    (
                                        entry
                                        for entry in listed
                                        if not entry["used"]
                                        and entry["family"] == difference["family"]
                                        and entry["currency"] == difference["currency"]
                                        and entry["level"] == difference["level"]
                                        and entry["history"] == difference["history"]
                                        and entry["refresh"] == difference["refresh"]
                                    ),
                                    None,
                                )
                                if match is None:
                                    raise IbkrGenerationError(
                                        "Flex refresh differs from accepted overlapping history "
                                        "in a way no declared overlap equivalence names"
                                    )
                                match["used"] = True
                        overlap_count += 1
                        # the accepted history wins over an equivalent refresh, but the account
                        # still has refresh coverage
                        refresh_accounts.add(statement.raw_account_id)
                        continue
                statements[key] = statement
                if accepted_role == "REFRESH_FLEX_ACTIVITY":
                    refresh_accounts.add(statement.raw_account_id)
    if collect is None:
        for key, entries in equivalences.items():
            if key not in overlapped or any(not entry["used"] for entry in entries):
                raise IbkrGenerationError(
                    "a declared overlap equivalence matches no difference of the overlap"
                )
    if not statements:
        raise IbkrGenerationError("no primary Flex statements were parsed")
    return (
        [statements[key] for key in sorted(statements)],
        frozenset(refresh_accounts),
        overlap_count,
    )


_OVERLAP_CASH_REASON: Final = (
    "a one-day Flex pull cannot carry month/year-to-date broker interest: accepted history "
    "holds the value, the refresh holds none; accepted history wins"
)
_OVERLAP_ROW_REASON: Final = (
    "a one-day Flex pull does not list a currency row that holds only month/year-to-date broker "
    "interest (every other figure zero or absent); accepted history keeps the row"
)


def _accrual_reason(difference: Mapping[str, Any]) -> str:
    def net(rows: Sequence[Sequence[Any]]) -> Decimal:
        return sum(
            ((row[1] or Decimal(0)) + (row[2] or Decimal(0)) for row in rows),
            Decimal(0),
        )

    return (
        "interest accrual gross split differs between accepted history and the refresh while the "
        f"net (accrued plus reversal) is identical ({format(net(difference['history']), 'f')}); "
        "accepted history wins"
    )


def derive_overlap_equivalence_entries(
    sources: Sequence[tuple[str, str, Path]],
) -> list[dict[str, Any]]:
    """The canonical, sorted equivalence entries for a spec's overlapping sources.

    The listing is derived with the builder's own comparison (never hand written); the
    generator tool ``tools/ibkr_overlap_equivalences.py`` writes it.
    """

    found: list[dict[str, Any]] = []
    _statements(sources, None, collect=found)
    entries = [
        _overlap_entry(
            item["key"][0],
            item["key"][1],
            item["difference"],
            _OVERLAP_CASH_REASON
            if item["difference"]["family"] == _OVERLAP_FAMILY_CASH
            else _OVERLAP_ROW_REASON
            if item["difference"]["family"] == _OVERLAP_FAMILY_AGGREGATES_ROW
            else _accrual_reason(item["difference"]),
        )
        for item in found
    ]
    return sorted(
        entries,
        key=lambda e: (
            e["raw_account_id"],
            e["report_date"],
            e["family"],
            e["currency"],
            e["level_of_detail"],
        ),
    )


def derive_overlap_equivalence_entries_for_spec(
    spec_path: Path,
) -> list[dict[str, Any]]:
    """``derive_overlap_equivalence_entries`` for the sources of a generation spec file."""

    spec = _load_spec(spec_path)
    roots = _roots(spec["roots"])
    sources, _ = _sources(
        spec["sources"],
        roots,
        _date(spec["as_of_date"], "spec.as_of_date"),
        _integer(spec["schema_version"], "schema_version"),
    )
    return derive_overlap_equivalence_entries(sources)


def _parse_non_trading_days(value: object) -> frozenset[date]:
    """Weekdays on which the market was closed, so no statement exists, each with the
    ruling it rests on."""

    if value is None:
        return frozenset()
    days: set[date] = set()
    for item in _objects(value, "declared_non_trading_days"):
        _strict(item, {"date", "provenance"}, "declared_non_trading_day")
        _text(item["provenance"], "non_trading_day.provenance")
        day = date.fromisoformat(_text(item["date"], "non_trading_day.date"))
        if day.weekday() >= 5 or day in days:
            raise IbkrGenerationError(
                "declared non-trading day must be a unique weekday"
            )
        days.add(day)
    return frozenset(days)


def _next_weekday(day: date, closed: frozenset[date] = frozenset()) -> date:
    candidate = day + timedelta(days=1)
    while candidate.weekday() >= 5 or candidate in closed:
        candidate += timedelta(days=1)
    return candidate


def _previous_weekday_or_same(day: date) -> date:
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _flex_history_coverage(
    statements: Sequence[FlexDailyStatement],
    crosswalk: Mapping[str, str],
    declared_gaps: frozenset[str] = frozenset(),
    non_trading_days: frozenset[date] = frozenset(),
) -> dict[str, Any]:
    """Project exact selected statement days under the account weekday calendar.

    Every account's history must also reach the latest statement day of the generation (the last
    weekday on or before the newest statement): an account that stops earlier is refused unless
    its exact gap atom is a declared general exclusion (a retired account the owner ruled
    outside the strategy perimeter).  The between-days gaps stay reported as before.
    """

    by_account: dict[str, dict[date, set[str]]] = {}
    for statement in statements:
        account_id = crosswalk.get(statement.raw_account_id)
        if account_id is None:
            raise IbkrGenerationError("Flex coverage account is outside the crosswalk")
        if statement.report_date in non_trading_days:
            raise IbkrGenerationError(
                "a statement exists on a declared non-trading day: "
                + statement.report_date.isoformat()
            )
        by_account.setdefault(account_id, {}).setdefault(
            statement.report_date, set()
        ).add(statement.artifact_id)
    accounts: list[dict[str, Any]] = []
    known_gaps: list[str] = []
    latest_day = _previous_weekday_or_same(max(item.report_date for item in statements))
    for account_id in sorted(by_account):
        dated_artifacts = by_account[account_id]
        days = sorted(dated_artifacts)
        intervals: list[dict[str, Any]] = []
        interval_start = days[0]
        interval_end = days[0]
        interval_artifacts = set(dated_artifacts[days[0]])
        for day in days[1:]:
            if day not in {
                interval_end + timedelta(days=1),
                _next_weekday(interval_end, non_trading_days),
            }:
                intervals.append(
                    {
                        "effective_end": interval_end.isoformat(),
                        "effective_start": interval_start.isoformat(),
                        "source_artifact_ids": sorted(interval_artifacts),
                    }
                )
                known_gaps.append(
                    f"missing weekday statement for {account_id}: "
                    f"{interval_end.isoformat()} to {day.isoformat()}"
                )
                interval_start = day
                interval_artifacts = set()
            interval_end = day
            interval_artifacts.update(dated_artifacts[day])
        intervals.append(
            {
                "effective_end": interval_end.isoformat(),
                "effective_start": interval_start.isoformat(),
                "source_artifact_ids": sorted(interval_artifacts),
            }
        )
        if days[-1] < latest_day:
            atom = (
                f"missing weekday statement for {account_id}: "
                f"{days[-1].isoformat()} to {latest_day.isoformat()}"
            )
            if atom not in declared_gaps:
                raise IbkrGenerationError(
                    "an account's Flex history does not reach the latest statement day: "
                    + atom
                )
            known_gaps.append(atom)
        accounts.append(
            {
                "account_id": account_id,
                "intervals": intervals,
                "statement_count": len(days),
            }
        )
    return {
        "accounts": accounts,
        "calendar": "WEEKDAY_SOURCE_CALENDAR",
        "fact_type": "FLEX_FINALIZED_HISTORY",
        "known_gaps": known_gaps,
        "status": ("PARTIAL" if known_gaps else "COMPLETE_WITHIN_DECLARED_BOUNDARY"),
    }


def _tws_source(
    sources: Sequence[tuple[str, str, Path]],
) -> tuple[TwsSnapshot, str] | None:
    matches = [item for item in sources if item[1] == "TWS_CURRENT_SNAPSHOT"]
    if not matches:
        return None
    if len(matches) != 1:
        raise IbkrGenerationError("exactly one TWS snapshot is allowed")
    artifact_id, _, path = matches[0]
    source_hash, _ = hash_file(path)
    try:
        snapshot = load_tws_snapshot(path, source_sha256=source_hash)
    except FlexValidationError as exc:
        raise IbkrGenerationError(str(exc)) from exc
    return snapshot, artifact_id


def _baseline_ibkr_curves(catalog: Mapping[str, Any]) -> dict[str, dict[date, Decimal]]:
    curves: dict[str, dict[date, Decimal]] = {}
    for row in _objects(catalog.get("nav_observations"), "baseline.nav_observations"):
        if row.get("provider") != "IBKR":
            continue
        account_id = _text(row.get("account_id"), "baseline.nav.account_id")
        amount = _object(row.get("nav"), "baseline.nav.amount")
        if amount.get("status") != "AVAILABLE":
            continue
        value = Decimal(_text(amount.get("value"), "baseline.nav.value"))
        curves.setdefault(account_id, {})[
            _date(row.get("as_of_date"), "baseline.nav.date")
        ] = value
    if not curves:
        raise IbkrGenerationError("baseline contains no accepted IBKR NAV curves")
    return curves


def _crosswalk(
    statements: Sequence[FlexDailyStatement],
    catalog: Mapping[str, Any],
    minimum_overlap: int,
    *,
    declared_zero_activity: Sequence[dict[str, str]] = (),
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    declared_zero_activity_ids = {d["raw_account_id"] for d in declared_zero_activity}
    raw_curves: dict[str, dict[date, Decimal]] = {}
    for statement in statements:
        raw_curves.setdefault(statement.raw_account_id, {})[statement.report_date] = (
            statement.nav
        )
    accepted = _baseline_ibkr_curves(catalog)
    mapping: dict[str, str] = {}
    proof: list[dict[str, Any]] = []
    for raw_id, curve in raw_curves.items():
        candidates: list[tuple[str, int]] = []
        for account_id, baseline_curve in accepted.items():
            overlap = set(curve) & set(baseline_curve)
            if len(overlap) < minimum_overlap:
                continue
            if all(curve[day] == baseline_curve[day] for day in overlap):
                candidates.append((account_id, len(overlap)))
        if len(candidates) != 1:
            if raw_id in declared_zero_activity_ids:
                # A declared zero-activity account carrying a Flex NAV curve is
                # an abuse of the declaration — name the atom, fail closed.
                atom = (
                    "declared_zero_activity_abuse:flex_activity:"
                    f"{hashlib.sha256(raw_id.encode()).hexdigest()[:16]}"
                )
                raise IbkrGenerationError(
                    f"{atom}: declared zero-activity account has Flex activity"
                )
            raise IbkrGenerationError(
                "raw account NAV curve lacks one unique exact match"
            )
        account_id, count = candidates[0]
        mapping[raw_id] = account_id
        proof.append(
            {
                "account_id": account_id,
                "exact_match_count": count,
                "match_method": "EXACT_ACCEPTED_NAV_CURVE",
                "status": "PASS",
            }
        )
    # Declared zero-activity accounts: attestation-based mapping.
    # Declared raw accounts may share an internal account with an existing
    # NAV-mapped raw account (Flex label alias).
    declared_raw_ids: set[str] = set()
    for decl in declared_zero_activity:
        raw_id = decl["raw_account_id"]
        internal_id = decl["internal_account_id"]
        if raw_id in mapping and raw_id not in declared_raw_ids:
            raise IbkrGenerationError(
                "declared zero-activity account is already crosswalk-mapped"
                " via NAV curve"
            )
        if internal_id in mapping.values() and raw_id not in mapping:
            mapping[raw_id] = internal_id
            proof.append(
                {
                    "account_id": internal_id,
                    "exact_match_count": 0,
                    "match_method": "DECLARED_ZERO_ACTIVITY_SHARED_INTERNAL",
                    "provenance": decl["provenance"],
                    "status": "PASS",
                }
            )
        elif internal_id not in accepted:
            raise IbkrGenerationError(
                "declared zero-activity account internal account is not in baseline"
            )
        else:
            if raw_id not in mapping:
                mapping[raw_id] = internal_id
                proof.append(
                    {
                        "account_id": internal_id,
                        "exact_match_count": 0,
                        "match_method": "DECLARED_ZERO_ACTIVITY",
                        "provenance": decl["provenance"],
                        "status": "PASS",
                    }
                )
        declared_raw_ids.add(raw_id)
    non_declared = {k: v for k, v in mapping.items() if k not in declared_raw_ids}
    if len(set(non_declared.values())) != len(non_declared) or set(
        mapping.values()
    ) != set(accepted):
        raise IbkrGenerationError("account crosswalk is not a complete bijection")
    return mapping, sorted(proof, key=lambda item: str(item["account_id"]))


def _strategy_for_date(
    assignments: Sequence[Mapping[str, Any]], account_id: str, observed: date
) -> tuple[str, str | None]:
    mapped: list[str] = []
    for item in assignments:
        if (
            item.get("account_id") != account_id
            or item.get("mapping_status") != "MAPPED"
        ):
            continue
        start = item.get("effective_start")
        end = item.get("effective_end")
        if start is not None and observed < _date(start, "assignment.start"):
            continue
        if end is not None and observed > _date(end, "assignment.end"):
            continue
        mapped.append(_text(item.get("strategy_id"), "assignment.strategy_id"))
    if len(mapped) == 1:
        return "MAPPED", mapped[0]
    return "UNMAPPED", None


def _dedupe(records: Sequence[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    accepted: dict[str, dict[str, Any]] = {}
    for record in records:
        record_id = _text(record.get("record_id"), f"{name}.record_id")
        prior = accepted.get(record_id)
        if prior is not None and prior != record:
            raise IbkrGenerationError(f"conflicting {name} record identity")
        accepted[record_id] = record
    return [accepted[key] for key in sorted(accepted)]


def _proven_position_transfer_pairs(
    statements: Sequence[FlexDailyStatement], crosswalk: Mapping[str, str]
) -> frozenset[tuple[str, FlexTransfer]]:
    """Return zero-cash position transfers with a proven internal counter-leg.

    A source base valuation is capital evidence only when exactly two distinct
    internal accounts report one shared provider activity with same-date,
    same-security, opposite directions, and exactly opposite source values.
    """

    candidates: dict[str, list[tuple[str, str, FlexTransfer]]] = {}
    for statement in statements:
        for transfer in statement.transfers:
            if transfer.cash_amount not in (
                None,
                Decimal("0"),
            ) or transfer.position_amount_in_base in (None, Decimal("0")):
                continue
            candidates.setdefault(transfer.transaction_id, []).append(
                (statement.raw_account_id, statement.base_currency, transfer)
            )

    proven: set[tuple[str, FlexTransfer]] = set()
    for legs in candidates.values():
        if len(legs) != 2:
            continue
        (
            (left_raw_account, left_base_currency, left),
            (
                right_raw_account,
                right_base_currency,
                right,
            ),
        ) = legs
        if {left.direction.upper(), right.direction.upper()} != {"IN", "OUT"}:
            continue
        incoming = left if left.direction.upper() == "IN" else right
        outgoing = right if incoming is left else left
        left_position_amount = left.position_amount_in_base
        right_position_amount = right.position_amount_in_base
        incoming_position_amount = incoming.position_amount_in_base
        outgoing_position_amount = outgoing.position_amount_in_base
        if (
            left_raw_account == right_raw_account
            or crosswalk[left_raw_account] == crosswalk[right_raw_account]
            or not left.reported_account_matches_statement
            or not right.reported_account_matches_statement
            or left.transfer_type.upper() != "INTERNAL"
            or right.transfer_type.upper() != "INTERNAL"
            or left_base_currency != right_base_currency
            or left.event_date != right.event_date
            or left.conid is None
            or left.conid != right.conid
            or left_position_amount is None
            or right_position_amount is None
            or incoming_position_amount is None
            or outgoing_position_amount is None
            or left_position_amount != -right_position_amount
            or incoming_position_amount <= 0
            or outgoing_position_amount >= 0
        ):
            continue
        proven.update((raw_account, transfer) for raw_account, _, transfer in legs)
    return frozenset(proven)


# residual NAV tolerated after the broker's closure date (sub-cent interest settles after it)
_CLOSED_RESIDUAL_NAV: Final = Decimal("0.01")


def _closed_accounts(
    statements: Sequence[FlexDailyStatement], crosswalk: Mapping[str, str]
) -> list[dict[str, str]]:
    """The accounts the broker's own AccountInformation states as closed, with the closure date.

    One date per account.  A statement that states none is not a contradiction: AccountInformation
    is as of the pull, and a pull made before the closure (a refresh of earlier days) is empty.
    """

    by_raw: dict[str, list[FlexDailyStatement]] = defaultdict(list)
    for statement in statements:
        by_raw[statement.raw_account_id].append(statement)
    rows: list[dict[str, str]] = []
    for raw_id, items in sorted(by_raw.items()):
        ordered = sorted(items, key=lambda item: item.report_date)
        dates = {item.account_date_closed for item in ordered} - {None}
        if not dates:
            continue
        if len(dates) != 1:
            raise IbkrGenerationError(
                "statements state different account closure dates"
            )
        if raw_id not in crosswalk:
            continue
        closed = next(iter(dates))
        assert closed is not None
        # the stated date is checked against the statements it claims to close, never relayed
        if not ordered[0].report_date <= closed <= ordered[-1].report_date:
            raise IbkrGenerationError(
                "an account closure date lies outside the statements of the account"
            )
        for item in ordered:
            if (
                item.account_date_closed is None
                and item.report_date > closed
                and (item.when_generated is None or item.when_generated > closed)
            ):
                raise IbkrGenerationError(
                    "a statement pulled after the stated account closure date does not state it"
                )
            if item.report_date > closed and (
                item.positions
                or item.trades
                or item.cash_transactions
                or item.transfers
                or item.corporate_actions
                or abs(item.nav) > _CLOSED_RESIDUAL_NAV
            ):
                raise IbkrGenerationError(
                    "an account has activity or value after its stated closure date"
                )
        rows.append(
            {"account_id": crosswalk[raw_id], "closed_date": closed.isoformat()}
        )
    return sorted(rows, key=lambda row: row["account_id"])


def _normalize(
    statements: Sequence[FlexDailyStatement],
    baseline: Mapping[str, Any],
    crosswalk: Mapping[str, str],
    proof: Sequence[dict[str, Any]],
    refresh_raw_account_ids: frozenset[str],
    flex_overlap_count: int,
    tws_source: tuple[TwsSnapshot, str] | None,
    *,
    overlap_equivalence_count: int = 0,
    flex_only: bool = False,
    declared_zero_activity_raw_ids: frozenset[str] = frozenset(),
    flex_history_coverage: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    accounts_by_id = {
        _text(item.get("account_id"), "account.account_id"): item
        for item in _objects(baseline.get("accounts"), "baseline.accounts")
    }
    assignments = _objects(baseline.get("assignments"), "baseline.assignments")
    securities: dict[str, dict[str, Any]] = {}
    nav: list[dict[str, Any]] = []
    change_in_nav_observations: list[dict[str, Any]] = []
    positions: list[dict[str, Any]] = []
    transactions: list[dict[str, Any]] = []
    financing_cost_observations: list[dict[str, Any]] = []
    financing_liability_observations: list[dict[str, Any]] = []
    leverage_exposure_observations: list[dict[str, Any]] = []
    flows: list[dict[str, Any]] = []
    corporate_actions: list[dict[str, Any]] = []
    rates: list[dict[str, Any]] = []
    tws_account_values: list[dict[str, Any]] = []
    tws_positions: list[dict[str, Any]] = []
    account_scope_mismatches = 0
    proven_position_transfers = _proven_position_transfer_pairs(statements, crosswalk)

    def security(conid: str | None, currency: str) -> str | None:
        if conid is None:
            return None
        security_id = _security_id(conid)
        securities.setdefault(
            security_id,
            {
                "currency": currency,
                "provider": "IBKR",
                "provider_identifier_sha256": hashlib.sha256(
                    conid.encode()
                ).hexdigest(),
                "security_id": security_id,
            },
        )
        return security_id

    def observed_amount(
        value: Decimal | None, currency: str, available: bool = True
    ) -> dict[str, str | None]:
        return (
            {
                "currency": currency,
                "status": "AVAILABLE",
                "value": decimal_text(value),
            }
            if value is not None and available
            else {"currency": currency, "status": "UNAVAILABLE", "value": None}
        )

    def source_row(
        prefix: str,
        payload: dict[str, Any],
        *,
        available: bool,
        value: Decimal | None,
        currency: str,
    ) -> dict[str, Any]:
        row = {
            "account_id": account_id,
            "amount": observed_amount(value, currency, available),
            "classification": payload["classification"],
            "measurement_basis": payload["measurement_basis"],
            "source_account_scope": (
                "STATEMENT_ACCOUNT" if available else "AMBIGUOUS_REPORTED_ACCOUNT"
            ),
            "source_artifact_id": statement.artifact_id,
            "source_record_id": payload["source_record_id"],
            "source_section": payload["source_section"],
            "source_field": payload["source_field"],
        }
        return {"record_id": _record_id(prefix, row), **row}

    for statement in statements:
        account_id = crosswalk[statement.raw_account_id]
        account = accounts_by_id.get(account_id)
        if account is None or account.get("base_currency") != statement.base_currency:
            raise IbkrGenerationError("Flex account currency differs from baseline")
        day = statement.report_date.isoformat()
        nav_payload = {
            "account_id": account_id,
            "as_of_date": day,
            "nav": {
                "currency": statement.base_currency,
                "status": "AVAILABLE",
                "value": decimal_text(statement.nav),
            },
            "source_artifact_id": statement.artifact_id,
            "value_basis": "ACCOUNT_TOTAL",
        }
        nav.append({"record_id": _record_id("nav", nav_payload), **nav_payload})

        for report in statement.cash_reports:
            # Flex states each currency's cash as a Currency line and the
            # account's net cash as one BaseCurrency / BASE_SUMMARY line.  An
            # account that borrows in its base currency (a margin loan) shows
            # its loan only on the base line.  A consumer sums ONE level.
            if report.level_of_detail == "Currency":
                aggregation = "CURRENCY"
                currency = report.currency
                debit_class, credit_class = "CASH_DEBIT_BALANCE", "CASH_BALANCE"
            elif (
                report.level_of_detail == "BaseCurrency"
                and report.currency == "BASE_SUMMARY"
            ):
                aggregation = "BASE_SUMMARY"
                currency = statement.base_currency
                debit_class, credit_class = (
                    "NET_CASH_DEBIT_BALANCE",
                    "NET_CASH_BALANCE",
                )
            else:
                continue
            report_available = report.reported_account_matches_statement
            for basis, field, value in (
                ("TRADE_DATE_CASH_BALANCE", "endingCash", report.ending_cash),
                (
                    "SETTLED_CASH_BALANCE",
                    "endingSettledCash",
                    report.ending_settled_cash,
                ),
            ):
                if value is None:
                    continue
                row = source_row(
                    "financing-liability",
                    {
                        "classification": debit_class if value < 0 else credit_class,
                        "measurement_basis": basis,
                        "source_record_id": (
                            f"cash-report:{account_id}:{report.to_date.isoformat()}"
                            f":{report.currency}:{report.level_of_detail}:{basis}"
                        ),
                        "source_section": "CashReportCurrency",
                        "source_field": field,
                    },
                    available=report_available,
                    value=value,
                    currency=currency,
                )
                row["aggregation_level"] = aggregation
                row["as_of_date"] = report.to_date.isoformat()
                row["period_start"] = report.from_date.isoformat()
                row["period_end"] = report.to_date.isoformat()
                financing_liability_observations.append(row)

        if (
            statement.interest_accruals_section_present
            and not statement.interest_accruals
            # every interest/financing component of the statement's own NAV must be zero
            and not statement.nav_interest_nonzero
        ):
            empty = source_row(
                "financing-cost",
                {
                    "classification": "NO_ACCRUALS_REPORTED",
                    "measurement_basis": "ACCRUAL_SECTION_EMPTY",
                    "source_record_id": (f"interest-accruals-empty:{account_id}:{day}"),
                    "source_section": "InterestAccruals",
                    "source_field": "section",
                },
                available=True,
                value=Decimal("0"),
                currency=statement.base_currency,
            )
            empty["source_amount"] = observed_amount(
                Decimal("0"), statement.base_currency, True
            )
            # whether the NAV states the accrual as an explicit zero, or is silent
            empty["nav_interest_accruals_stated"] = statement.nav_interest_stated
            empty["period_start"] = day
            empty["period_end"] = day
            empty["record_id"] = _record_id(
                "financing-cost",
                {k: v for k, v in empty.items() if k != "record_id"},
            )
            financing_cost_observations.append(empty)
        for accrual in statement.interest_accruals:
            accrual_available = accrual.reported_account_matches_statement
            for basis, field, value in (
                ("PERIOD_ACCRUAL", "interestAccrued", accrual.interest_accrued),
                ("ACCRUAL_REVERSAL", "accrualReversal", accrual.accrual_reversal),
                (
                    "ACCRUAL_BALANCE",
                    "endingAccrualBalance",
                    accrual.ending_accrual_balance,
                ),
            ):
                if value is None:
                    continue
                row = source_row(
                    "financing-cost",
                    {
                        "classification": "INTEREST_ACCRUAL_UNCLASSIFIED",
                        "measurement_basis": basis,
                        "source_record_id": (
                            f"interest-accrual:{account_id}:{accrual.from_date.isoformat()}"
                            f":{accrual.to_date.isoformat()}:{accrual.currency}:{basis}"
                        ),
                        "source_section": "InterestAccrualsCurrency",
                        "source_field": field,
                    },
                    available=accrual_available,
                    value=-value,
                    currency=accrual.currency,
                )
                row["source_amount"] = observed_amount(
                    value, accrual.currency, accrual_available
                )
                row["period_start"] = accrual.from_date.isoformat()
                row["period_end"] = accrual.to_date.isoformat()
                financing_cost_observations.append(row)

        for tier in statement.tier_interest:
            if tier.total_interest is None:
                continue
            tier_available = tier.reported_account_matches_statement
            native_tier_identity = {
                "balance_threshold": _optional_decimal_text(tier.balance_threshold),
                "code": tier.code,
                "commodities_interest": _optional_decimal_text(
                    tier.commodities_interest
                ),
                "commodities_principal": _optional_decimal_text(
                    tier.commodities_principal
                ),
                "from_account_sha256": _optional_sha256_text(tier.from_account),
                "ibukl_interest": _optional_decimal_text(tier.ibukl_interest),
                "ibukl_principal": _optional_decimal_text(tier.ibukl_principal),
                "rate": _optional_decimal_text(tier.rate),
                "securities_interest": _optional_decimal_text(tier.securities_interest),
                "securities_principal": _optional_decimal_text(
                    tier.securities_principal
                ),
                "tier_break": tier.tier_break,
                "to_account_sha256": _optional_sha256_text(tier.to_account),
                "total_interest": _optional_decimal_text(tier.total_interest),
                "total_principal": _optional_decimal_text(tier.total_principal),
            }
            native_tier_hash = hashlib.sha256(
                canonical_json_bytes(native_tier_identity)
            ).hexdigest()
            row = source_row(
                "financing-cost",
                {
                    "classification": (
                        "BROKER_DEBIT_INTEREST"
                        if tier.interest_type == "Debit Interest"
                        else "INTEREST_DETAIL_UNCLASSIFIED"
                    ),
                    "measurement_basis": "VALUE_DATE_INTEREST_DETAIL",
                    "source_record_id": (
                        f"tier-interest:{account_id}:{tier.value_date.isoformat()}"
                        f":{tier.report_date.isoformat()}:{tier.currency}:"
                        f"{tier.interest_type}:{native_tier_hash}"
                    ),
                    "source_section": "TierInterestDetail",
                    "source_field": "totalInterest",
                },
                available=tier_available,
                value=-tier.total_interest,
                currency=tier.currency,
            )
            row["source_amount"] = observed_amount(
                tier.total_interest, tier.currency, tier_available
            )
            row["value_date"] = tier.value_date.isoformat()
            row["accounting_date"] = tier.report_date.isoformat()
            row["tier_break"] = tier.tier_break
            row["balance_threshold"] = _optional_decimal_text(tier.balance_threshold)
            row["rate"] = _optional_decimal_text(tier.rate)
            row["securities_principal"] = _optional_decimal_text(
                tier.securities_principal
            )
            row["securities_interest"] = _optional_decimal_text(
                tier.securities_interest
            )
            row["commodities_principal"] = _optional_decimal_text(
                tier.commodities_principal
            )
            row["commodities_interest"] = _optional_decimal_text(
                tier.commodities_interest
            )
            row["ibukl_principal"] = _optional_decimal_text(tier.ibukl_principal)
            row["ibukl_interest"] = _optional_decimal_text(tier.ibukl_interest)
            row["total_principal"] = _optional_decimal_text(tier.total_principal)
            row["total_interest"] = _optional_decimal_text(tier.total_interest)
            row["code"] = tier.code
            row["allocation_scope"] = (
                "HASHED_NATIVE_ACCOUNTS"
                if tier.from_account is not None or tier.to_account is not None
                else "NO_NATIVE_ACCOUNT_ALLOCATION"
            )
            row["from_account_sha256"] = native_tier_identity["from_account_sha256"]
            row["to_account_sha256"] = native_tier_identity["to_account_sha256"]
            row["included_in_nav"] = None
            financing_cost_observations.append(row)
        if statement.change_in_nav_starting_value is not None:
            source_record_id = (
                f"change-in-nav:{account_id}:"
                f"{statement.change_in_nav_accounting_date.isoformat()}"
            )
            change_in_nav_observations.append(
                {
                    "account_id": account_id,
                    "accounting_date": statement.change_in_nav_accounting_date.isoformat(),
                    "components": [
                        {
                            "source_component_key": key,
                            "value": decimal_text(value),
                        }
                        for key, value in statement.change_in_nav_components
                    ],
                    "currency": statement.base_currency,
                    "ending_nav": decimal_text(statement.change_in_nav_ending_value),
                    "identity_tolerance": decimal_text(_CHANGE_IN_NAV_SOURCE_PRECISION),
                    "opening_nav": decimal_text(statement.change_in_nav_starting_value),
                    "source_artifact_id": statement.artifact_id,
                    "source_record_id": source_record_id,
                }
            )
        for position in statement.positions:
            security_id = security(position.conid, position.currency)
            assert security_id is not None
            status, strategy_id = _strategy_for_date(
                assignments, account_id, position.report_date
            )
            if not position.reported_account_matches_statement:
                status, strategy_id = "UNMAPPED", None
                account_scope_mismatches += 1
            position_payload: dict[str, Any] = {
                "account_id": account_id,
                "as_of_date": position.report_date.isoformat(),
                "mapping_status": status,
                "provider_account_scope": (
                    "STATEMENT_ACCOUNT"
                    if position.reported_account_matches_statement
                    else "AMBIGUOUS_REPORTED_ACCOUNT"
                ),
                "market_value": {
                    "currency": statement.base_currency,
                    "status": "AVAILABLE",
                    "value": decimal_text(
                        position.position_value * position.fx_rate_to_base
                    ),
                },
                "quantity": decimal_text(position.quantity),
                "security_id": security_id,
                "source_artifact_id": statement.artifact_id,
                "strategy_id": strategy_id,
            }
            position_fields: dict[str, object] = {
                # The identity the position's own OpenPosition element states on
                # its own statement date.  A conid can be reported under
                # more than one symbol over time and across listings (BSL and
                # BSLd, WILC and WILCF, RLYB and RLYB.OLD), so the symbol is never
                # resolved per conid: each position row keeps the symbol of the
                # element it was read from, and a row without one carries none.
                "symbol": position.symbol,
                "listing_exchange": position.listing_exchange,
                "asset_category": position.asset_category,
                "sub_category": position.sub_category,
                "multiplier": _optional_decimal_text(position.multiplier),
                "mark_price": _optional_decimal_text(position.mark_price),
                "side": position.side,
                "underlying_conid_sha256": (
                    hashlib.sha256(position.underlying_conid.encode()).hexdigest()
                    if position.underlying_conid is not None
                    else None
                ),
                "expiry": position.expiry,
                "strike": _optional_decimal_text(position.strike),
                "put_call": position.put_call,
            }
            for field_key, field_value in position_fields.items():
                if field_value is not None:
                    position_payload[field_key] = field_value
            positions.append(
                {
                    "record_id": _record_id("position", position_payload),
                    **position_payload,
                }
            )
        gross_value = sum(
            (
                abs(position.position_value * position.fx_rate_to_base)
                for position in statement.positions
            ),
            Decimal("0"),
        )
        # Each statement's own accountId binds its positions.  An OpenPositions section
        # with no rows is zero exposure; a missing section is not captured; a position
        # reported under another account makes the figure ambiguous (unavailable).
        gross_available = (
            statement.open_positions_section_present
            and statement.open_position_rows_suspect == 0
            and all(
                position.reported_account_matches_statement
                for position in statement.positions
            )
            and (
                bool(statement.positions)
                # zero exposure only when the section holds no row of any level and the
                # statement's own NAV reports no holdings
                or (
                    statement.open_position_rows_total == 0
                    and statement.nav_holdings_complete
                    and not statement.nav_holdings_nonzero
                )
            )
        )
        exposure_payload = {
            "classification": "HOLDINGS_GROSS_MARKET_VALUE",
            "measurement_basis": "GROSS_POSITION_MARKET_VALUE",
            "source_record_id": (
                f"gross-position-market-value:{account_id}:{statement.report_date.isoformat()}"
            ),
            "source_section": "OpenPosition",
            "source_field": "positionValue",
        }
        exposure = source_row(
            "leverage-exposure",
            exposure_payload,
            available=gross_available,
            value=gross_value if gross_available else None,
            currency=statement.base_currency,
        )
        if not gross_available and all(
            position.reported_account_matches_statement
            for position in statement.positions
        ):
            # the figure is unverifiable (LOT-only, unknown rows, NAV holdings not stated
            # or nonzero), not attributable to another account: say so
            exposure["source_account_scope"] = "STATEMENT_ACCOUNT"
            exposure["unavailable_reason"] = "OPEN_POSITIONS_UNVERIFIED"
        exposure["as_of_date"] = statement.report_date.isoformat()
        exposure["scope"] = "SUMMARY_HOLDINGS"
        # the id covers the final published row, scope, date and reason included
        exposure["record_id"] = _record_id(
            "leverage-exposure",
            {k: v for k, v in exposure.items() if k != "record_id"},
        )
        leverage_exposure_observations.append(exposure)
        for trade in statement.trades:
            security_id = security(trade.conid, trade.currency)
            status, strategy_id = _strategy_for_date(
                assignments, account_id, trade.event_date
            )
            if not trade.reported_account_matches_statement:
                status, strategy_id = "UNMAPPED", None
                account_scope_mismatches += 1
            payload: dict[str, Any] = {
                "account_id": account_id,
                "amount": {
                    "currency": trade.currency,
                    "status": "AVAILABLE",
                    "value": decimal_text(trade.net_cash),
                },
                "event_date": trade.event_date.isoformat(),
                "kind": f"TRADE:{trade.transaction_type}:{trade.buy_sell}",
                "mapping_status": status,
                "provider_account_scope": (
                    "STATEMENT_ACCOUNT"
                    if trade.reported_account_matches_statement
                    else "AMBIGUOUS_REPORTED_ACCOUNT"
                ),
                "provider_execution_id_sha256": hashlib.sha256(
                    trade.execution_id.encode()
                ).hexdigest(),
                "security_id": security_id,
                "source_artifact_id": statement.artifact_id,
                "strategy_id": strategy_id,
                # Source granularity of this execution: the time of day when
                # Flex reports one, otherwise the date only.
                "timing_granularity": (
                    "DATETIME" if trade.executed_time is not None else "DATE_ONLY"
                ),
            }
            if trade.executed_time is not None:
                payload["executed_time"] = trade.executed_time
            if trade.order_reference is not None:
                # The provider tag a nested strategy is resolved from (#567),
                # kept exactly as Flex reports it.
                payload["order_reference"] = trade.order_reference
            # Signed shares of the execution, so a nested strategy's holdings
            # can be rebuilt from the catalog.  Direction comes from buySell,
            # never from the sign Flex happens to give the magnitude; any other
            # buySell value states no direction and so no quantity.
            if trade.buy_sell in ("BUY", "SELL"):
                shares = abs(trade.quantity)
                payload["quantity"] = decimal_text(
                    -shares if trade.buy_sell == "SELL" else shares
                )
            if trade.trade_price is not None:
                payload["execution_price"] = decimal_text(trade.trade_price)
            if trade.close_price is not None:
                payload["close_price"] = decimal_text(trade.close_price)
            if trade.commission is not None:
                # ibCommission, exactly as Flex signs it (a cost is negative).
                payload["commission"] = {
                    "currency": trade.commission_currency or trade.currency,
                    "status": "AVAILABLE",
                    "value": decimal_text(trade.commission),
                }
            transactions.append(
                {"record_id": _record_id("transaction", payload), **payload}
            )
        for cash in statement.cash_transactions:
            if cash.level_of_detail != "DETAIL":
                # Flex SUMMARY rows are statement-level rollups. They can
                # duplicate or aggregate DETAIL activities and are retained in
                # the hash-bound source artifact, never as economic flows.
                continue
            status, strategy_id = _strategy_for_date(
                assignments, account_id, cash.event_date
            )
            if not cash.reported_account_matches_statement:
                status, strategy_id = "UNMAPPED", None
                account_scope_mismatches += 1
            common: dict[str, Any] = {
                "account_id": account_id,
                "amount": {
                    "currency": cash.currency,
                    "status": "AVAILABLE",
                    "value": decimal_text(cash.amount),
                },
                "event_date": cash.event_date.isoformat(),
                "mapping_status": status,
                "nav_recognition_date": cash.nav_recognition_date.isoformat(),
                "provider_activity_id_sha256": hashlib.sha256(
                    cash.transaction_id.encode()
                ).hexdigest(),
                "provider_account_scope": (
                    "STATEMENT_ACCOUNT"
                    if cash.reported_account_matches_statement
                    else "AMBIGUOUS_REPORTED_ACCOUNT"
                ),
                "source_artifact_id": statement.artifact_id,
                "strategy_id": strategy_id,
                "timing_granularity": (
                    "DATETIME" if cash.event_time is not None else "DATE_ONLY"
                ),
            }
            if cash.event_time is not None:
                common["event_time"] = cash.event_time
            cash_fields: dict[str, object] = {
                "level_of_detail": cash.level_of_detail,
                "activity_type": cash.activity_type,
                "description": cash.description,
                "settlement_date": (
                    cash.settlement_date.isoformat()
                    if cash.settlement_date is not None
                    else None
                ),
                "fx_rate_to_base": _optional_decimal_text(cash.fx_rate_to_base),
            }
            for field_key, field_value in cash_fields.items():
                if field_value is not None:
                    common[field_key] = field_value
            if cash.activity_type in {
                "Broker Interest Paid",
                "Broker Interest Received",
            }:
                paid_row = source_row(
                    "financing-cost",
                    {
                        "classification": (
                            "BROKER_INTEREST_PAID_UNCLASSIFIED"
                            if cash.activity_type == "Broker Interest Paid"
                            else "BROKER_INTEREST_NET_UNCLASSIFIED"
                        ),
                        "measurement_basis": "CASH_POSTING",
                        "source_record_id": (
                            "cash-transaction:"
                            f"{account_id}:{hashlib.sha256(cash.transaction_id.encode()).hexdigest()}"
                        ),
                        "source_section": "CashTransaction",
                        "source_field": "amount",
                    },
                    available=cash.reported_account_matches_statement,
                    value=-cash.amount,
                    currency=cash.currency,
                )
                paid_row["event_date"] = cash.event_date.isoformat()
                paid_row["accounting_date"] = cash.nav_recognition_date.isoformat()
                paid_row["settlement_date"] = (
                    cash.settlement_date.isoformat()
                    if cash.settlement_date is not None
                    else None
                )
                paid_row["source_amount"] = observed_amount(
                    cash.amount,
                    cash.currency,
                    cash.reported_account_matches_statement,
                )
                financing_cost_observations.append(paid_row)
            if cash.activity_type in _EXTERNAL_FLOW_TYPES:
                payload = {**common, "flow_type": "DEPOSIT_OR_WITHDRAWAL"}
                flows.append({"record_id": _record_id("flow", payload), **payload})
            else:
                payload = {
                    **common,
                    "kind": f"CASH_ACTIVITY:{cash.activity_type}",
                    "security_id": security(cash.conid, cash.currency),
                }
                transactions.append(
                    {"record_id": _record_id("transaction", payload), **payload}
                )
        for transfer in statement.transfers:
            status, strategy_id = _strategy_for_date(
                assignments, account_id, transfer.event_date
            )
            if not transfer.reported_account_matches_statement:
                status, strategy_id = "UNMAPPED", None
                account_scope_mismatches += 1
            amount: dict[str, str | None] = (
                {
                    "currency": transfer.currency,
                    "status": "AVAILABLE",
                    "value": decimal_text(transfer.cash_amount),
                }
                if transfer.cash_amount is not None and transfer.cash_amount != 0
                else {
                    "currency": statement.base_currency,
                    "status": "AVAILABLE",
                    "value": decimal_text(transfer.position_amount_in_base),
                }
                if (
                    transfer.position_amount_in_base is not None
                    and transfer.position_amount_in_base != 0
                    and (statement.raw_account_id, transfer)
                    in proven_position_transfers
                )
                else {
                    "currency": transfer.currency,
                    "status": "UNAVAILABLE",
                    "value": None,
                }
            )
            transfer_payload: dict[str, Any] = {
                "account_id": account_id,
                "amount": amount,
                "event_date": transfer.event_date.isoformat(),
                "flow_type": f"TRANSFER:{transfer.transfer_type}:{transfer.direction}",
                "mapping_status": status,
                "nav_recognition_date": transfer.nav_recognition_date.isoformat(),
                "provider_activity_id_sha256": hashlib.sha256(
                    transfer.transaction_id.encode()
                ).hexdigest(),
                "provider_account_scope": (
                    "STATEMENT_ACCOUNT"
                    if transfer.reported_account_matches_statement
                    else "AMBIGUOUS_REPORTED_ACCOUNT"
                ),
                "source_artifact_id": statement.artifact_id,
                "strategy_id": strategy_id,
                "timing_granularity": (
                    "DATETIME" if transfer.event_time is not None else "DATE_ONLY"
                ),
            }
            if transfer.event_time is not None:
                transfer_payload["event_time"] = transfer.event_time
            if (
                transfer.cash_amount in (None, Decimal("0"))
                and transfer.position_amount_in_base is not None
                and transfer.position_amount_in_base != 0
                and (statement.raw_account_id, transfer) in proven_position_transfers
            ):
                transfer_payload["value_basis"] = "POSITION_AMOUNT_IN_BASE"
            flows.append(
                {
                    "record_id": _record_id("flow", transfer_payload),
                    **transfer_payload,
                }
            )
        for action in statement.corporate_actions:
            status, strategy_id = _strategy_for_date(
                assignments, account_id, action.event_date
            )
            if not action.reported_account_matches_statement:
                status, strategy_id = "UNMAPPED", None
                account_scope_mismatches += 1
            action_amount = (
                ObservedAmount.available(action.amount, action.currency)
                if action.amount is not None
                else ObservedAmount.unavailable(action.currency)
            )
            provider_evidence = {
                "provider_account_scope": (
                    "STATEMENT_ACCOUNT"
                    if action.reported_account_matches_statement
                    else "AMBIGUOUS_REPORTED_ACCOUNT"
                ),
                "provider_activity_id_sha256": hashlib.sha256(
                    action.identity.encode()
                ).hexdigest(),
                "source_artifact_id": statement.artifact_id,
            }
            identity_payload = {
                "account_id": account_id,
                "amount": action_amount.to_dict(),
                "event_date": action.event_date.isoformat(),
                "kind": action.action_type,
                "mapping_status": status,
                "quantity": decimal_text(action.quantity)
                if action.quantity is not None
                else None,
                "security_id": security(action.conid, action.currency),
                "strategy_id": strategy_id,
                **provider_evidence,
            }
            record = CorporateAction(
                record_id=_record_id("corporate-action", identity_payload),
                account_id=account_id,
                event_date=action.event_date,
                kind=action.action_type,
                amount=action_amount,
                mapping_status=MappingStatus(status),
                strategy_id=strategy_id,
                security_id=security(action.conid, action.currency),
                quantity=action.quantity,
            )
            corporate_actions.append({**record.to_dict(), **provider_evidence})
        for rate in statement.rates:
            payload = {
                "as_of_date": rate.report_date.isoformat(),
                "from_currency": rate.from_currency,
                "rate": decimal_text(rate.rate),
                "source_artifact_id": statement.artifact_id,
                "to_currency": rate.to_currency,
            }
            rates.append({"record_id": _record_id("fx", payload), **payload})

    observed_dates = sorted({item.report_date for item in statements})
    flex_as_of = max(observed_dates)
    tws_state: dict[str, Any]
    tws_check: dict[str, Any]
    tws_coverage: dict[str, Any]
    tws_identity_partial = False
    topology_gaps: list[str] = []
    tws_gaps: list[str] = []
    if flex_only:
        # No TWS evidence exists in this generation. tws_coverage only accumulates the
        # Flex-side declared-zero-activity atoms and is never emitted as TWS coverage.
        tws_state = {}
        tws_check = {}
        tws_coverage = {"known_gaps": []}
    elif tws_source is None:
        tws_state = {
            "account_summary_value_count": 0,
            "execution_count": 0,
            "managed_account_count": 0,
            "mapped_account_summary_value_count": 0,
            "mapped_position_count": 0,
            "observed_at": None,
            "open_order_count": 0,
            "order_status_count": 0,
            "order_visibility": "UNAVAILABLE",
            "position_count": 0,
            "status": "UNAVAILABLE",
            "unmapped_account_summary_value_count": 0,
            "unmapped_position_count": 0,
        }
        tws_check = {"check_id": "tws-current-overlap", "status": "UNAVAILABLE"}
        tws_coverage = {
            "fact_type": "TWS_CURRENT_STATE",
            "known_gaps": ["No separately authorized TWS snapshot was supplied"],
            "status": "FAILED",
        }
    else:
        snapshot, snapshot_artifact_id = tws_source
        accepted_current_accounts = frozenset(crosswalk)
        flex_execution_ids = frozenset(
            trade.execution_id for statement in statements for trade in statement.trades
        )
        reconciliation = reconcile_tws_snapshot(
            snapshot,
            accepted_raw_account_ids=accepted_current_accounts,
            flex_execution_ids=flex_execution_ids,
            flex_as_of=flex_as_of,
        )
        tws_identity_partial = reconciliation.account_identity_status != "PASS"
        observed_at = snapshot.observed_at.isoformat().replace("+00:00", "Z")
        snapshot_date = snapshot.observed_at.date()
        unmapped_positions = 0
        unmapped_position_accounts: set[str] = set()
        for current_position in snapshot.positions:
            current_account_id = crosswalk.get(current_position.raw_account_id)
            if current_account_id is None:
                unmapped_positions += 1
                unmapped_position_accounts.add(current_position.raw_account_id)
                continue
            account = accounts_by_id[current_account_id]
            currency = current_position.currency or _text(
                account.get("base_currency"), "account.base_currency"
            )
            security_id = security(current_position.conid, currency)
            assert security_id is not None
            status, strategy_id = _strategy_for_date(
                assignments, current_account_id, snapshot_date
            )
            current_payload: dict[str, Any] = {
                "account_id": current_account_id,
                "mapping_status": status,
                "market_value": {
                    "currency": _text(
                        account.get("base_currency"), "account.base_currency"
                    ),
                    "status": "UNAVAILABLE",
                    "value": None,
                },
                "observed_at": observed_at,
                "provider_account_scope": "TWS_MANAGED_ACCOUNT",
                "quantity": decimal_text(current_position.quantity),
                "security_id": security_id,
                "source_artifact_id": snapshot_artifact_id,
                "strategy_id": strategy_id,
            }
            tws_positions.append(
                {
                    "record_id": _record_id("tws-position", current_payload),
                    **current_payload,
                }
            )

        managed_accounts = frozenset(snapshot.raw_account_ids)
        unmapped_account_values = 0
        unmapped_account_value_accounts: set[str] = set()
        for account_value in snapshot.account_values:
            current_account_id = crosswalk.get(account_value.raw_account_id)
            if current_account_id is None:
                unmapped_account_values += 1
                unmapped_account_value_accounts.add(account_value.raw_account_id)
                continue
            account = accounts_by_id[current_account_id]
            currency = (
                _text(account.get("base_currency"), "account.base_currency")
                if account_value.currency == "BASE"
                else account_value.currency
            )
            account_value_payload: dict[str, Any] = {
                "account_id": current_account_id,
                "observed_at": observed_at,
                "provider_account_scope": (
                    "TWS_MANAGED_ACCOUNT"
                    if account_value.raw_account_id in managed_accounts
                    else "TWS_ACCOUNT_SUMMARY_ONLY"
                ),
                "source_artifact_id": snapshot_artifact_id,
                "tag": account_value.tag,
                "value": {
                    "currency": currency,
                    "status": "AVAILABLE",
                    "value": decimal_text(account_value.value),
                },
            }
            tws_account_values.append(
                {
                    "record_id": _record_id("tws-account-value", account_value_payload),
                    **account_value_payload,
                }
            )

        order_visibility = (
            "ZERO_ROWS_OBSERVED_NOT_VISIBILITY_PROOF"
            if snapshot.open_order_count == 0 and snapshot.order_status_count == 0
            else "OBSERVED_API_ORDER_STATE"
        )
        tws_state = {
            "account_summary_value_count": len(snapshot.account_values),
            "execution_count": len(snapshot.executions),
            "managed_account_count": len(snapshot.raw_account_ids),
            "mapped_account_summary_value_count": len(tws_account_values),
            "mapped_position_count": len(tws_positions),
            "observed_at": observed_at,
            "open_order_count": snapshot.open_order_count,
            "order_status_count": snapshot.order_status_count,
            "order_visibility": order_visibility,
            "position_count": len(snapshot.positions),
            "status": "CAPTURED_PARTIAL" if tws_identity_partial else "CAPTURED",
            "unmapped_account_summary_value_count": unmapped_account_values,
            "unmapped_position_count": unmapped_positions,
        }
        tws_check = {
            "check_id": "tws-current-overlap",
            **reconciliation.to_dict(),
            "status": (
                "PASS" if reconciliation.account_identity_status == "PASS" else "REVIEW"
            ),
        }
        if tws_identity_partial:
            snapshot_ids = frozenset(snapshot.raw_account_ids)
            # flex_only = normal under Flex authority — no atom emitted
            for raw_id in sorted(snapshot_ids - accepted_current_accounts):
                if raw_id in declared_zero_activity_raw_ids:
                    continue
                atom = (
                    f"account_topology:snapshot_only:"
                    f"{hashlib.sha256(raw_id.encode()).hexdigest()[:16]}"
                )
                tws_gaps.append(atom)
                topology_gaps.append(atom)
        for raw_id in sorted(unmapped_position_accounts):
            if raw_id not in declared_zero_activity_raw_ids:
                tws_gaps.append(
                    f"unmapped_tws_position:"
                    f"{hashlib.sha256(raw_id.encode()).hexdigest()[:16]}"
                )
        for raw_id in sorted(unmapped_account_value_accounts):
            if raw_id not in declared_zero_activity_raw_ids:
                tws_gaps.append(
                    f"unmapped_tws_value:"
                    f"{hashlib.sha256(raw_id.encode()).hexdigest()[:16]}"
                )
        if order_visibility == "ZERO_ROWS_OBSERVED_NOT_VISIBILITY_PROOF":
            tws_gaps.append(
                "Zero API order rows do not prove complete order visibility"
            )
        tws_coverage = {
            "fact_type": "TWS_CURRENT_STATE",
            "known_gaps": tws_gaps,
            "status": "PARTIAL" if tws_gaps else "COMPLETE_WITHIN_DECLARED_BOUNDARY",
        }

    # Declared zero-activity accounts must have no activity in Flex or TWS.
    if declared_zero_activity_raw_ids and (tws_source is not None or flex_only):
        for statement in statements:
            if statement.raw_account_id in declared_zero_activity_raw_ids:
                if (
                    statement.positions
                    or statement.trades
                    or statement.cash_transactions
                    or statement.transfers
                    or statement.corporate_actions
                ):
                    atom = (
                        "declared_zero_activity_abuse:flex_activity:"
                        f"{hashlib.sha256(statement.raw_account_id.encode()).hexdigest()[:16]}"
                    )
                    tws_gaps.append(atom)
                    tws_coverage["known_gaps"].append(atom)
        if tws_source is not None:
            abuse_snapshot = tws_source[0]
            for tws_pos in abuse_snapshot.positions:
                if tws_pos.raw_account_id in declared_zero_activity_raw_ids:
                    atom = (
                        "declared_zero_activity_abuse:tws_position:"
                        f"{hashlib.sha256(tws_pos.raw_account_id.encode()).hexdigest()[:16]}"
                    )
                    tws_gaps.append(atom)
                    tws_coverage["known_gaps"].append(atom)
            # A genuinely empty account may still carry ZERO-valued summary rows;
            # only nonzero values or real executions disprove the declaration.
            for tws_value in abuse_snapshot.account_values:
                if (
                    tws_value.raw_account_id in declared_zero_activity_raw_ids
                    and tws_value.value != 0
                ):
                    atom = (
                        "declared_zero_activity_abuse:tws_value:"
                        f"{hashlib.sha256(tws_value.raw_account_id.encode()).hexdigest()[:16]}"
                    )
                    tws_gaps.append(atom)
                    tws_coverage["known_gaps"].append(atom)
            for tws_exec in abuse_snapshot.executions:
                if tws_exec.raw_account_id in declared_zero_activity_raw_ids:
                    atom = (
                        "declared_zero_activity_abuse:tws_execution:"
                        f"{hashlib.sha256(tws_exec.raw_account_id.encode()).hexdigest()[:16]}"
                    )
                    tws_gaps.append(atom)
                    tws_coverage["known_gaps"].append(atom)
        if not flex_only:
            tws_coverage["status"] = (
                "PARTIAL"
                if tws_coverage["known_gaps"]
                else "COMPLETE_WITHIN_DECLARED_BOUNDARY"
            )

    flex_coverage: dict[str, Any] = (
        dict(flex_history_coverage)
        if flex_history_coverage is not None
        else {
            "fact_type": "FLEX_FINALIZED_HISTORY",
            "known_gaps": [],
            "status": "COMPLETE_WITHIN_DECLARED_BOUNDARY",
        }
    )
    if flex_only and tws_coverage["known_gaps"]:
        flex_coverage = {
            **flex_coverage,
            "known_gaps": [*flex_coverage["known_gaps"], *tws_coverage["known_gaps"]],
            "status": "PARTIAL",
        }
    catalog: dict[str, Any] = {
        "accounts": [
            {
                "account_id": account_id,
                "base_currency": accounts_by_id[account_id]["base_currency"],
                "provider": "IBKR",
                "role": accounts_by_id[account_id]["role"],
            }
            for account_id in sorted(set(crosswalk.values()))
        ],
        "as_of_date": max(
            flex_as_of,
            tws_source[0].observed_at.date() if tws_source is not None else flex_as_of,
        ).isoformat(),
        "catalog_schema_version": (
            FLEX_ONLY_CATALOG_SCHEMA_VERSION if flex_only else CATALOG_SCHEMA_VERSION
        ),
        "corporate_actions": _dedupe(corporate_actions, "corporate action"),
        "crosswalk_proof": list(proof),
        **(
            {"closed_accounts": closed}
            if (closed := _closed_accounts(statements, crosswalk))
            else {}
        ),
        "change_in_nav_observations": sorted(
            change_in_nav_observations,
            key=lambda item: (item["account_id"], item["accounting_date"]),
        ),
        "fact_coverage": [
            flex_coverage,
            *([] if flex_only else [tws_coverage]),
            {
                "fact_type": "CORPORATE_ACTION_PROJECTION",
                "known_gaps": [],
                "status": "COMPLETE_WITHIN_DECLARED_BOUNDARY",
            },
            {
                "fact_type": "PROVIDER_ACCOUNT_SCOPE",
                "known_gaps": [
                    *(
                        [
                            "Some activity rows report an account identifier different "
                            "from the enclosing statement; those rows are not strategy-mapped"
                        ]
                        if account_scope_mismatches
                        else []
                    ),
                    *topology_gaps,
                ],
                "status": (
                    "PARTIAL"
                    if account_scope_mismatches or topology_gaps
                    else "COMPLETE_WITHIN_DECLARED_BOUNDARY"
                ),
            },
        ],
        "flows": _dedupe(flows, "flow"),
        "financing_cost_observations": _dedupe(
            financing_cost_observations, "financing cost observation"
        ),
        "financing_liability_observations": _dedupe(
            financing_liability_observations, "financing liability observation"
        ),
        "fx_observations": _dedupe(rates, "FX"),
        "leverage_exposure_observations": _dedupe(
            leverage_exposure_observations, "leverage exposure observation"
        ),
        "nav_observations": _dedupe(nav, "NAV"),
        "positions": _dedupe(positions, "position"),
        "provider_id": "ibkr",
        "reconciliation_checks": [
            {
                "check_id": "flex-nav-to-change-in-nav",
                "record_count": len(statements),
                "status": "PASS",
            },
            {
                "check_id": "raw-account-to-internal-bijection",
                "record_count": len(crosswalk),
                "status": "PASS",
            },
            {
                "check_id": "flex-refresh-overlap",
                "record_count": flex_overlap_count,
                "status": "PASS" if refresh_raw_account_ids else "UNAVAILABLE",
            },
            *(
                [
                    {
                        "check_id": "flex-overlap-declared-equivalences",
                        "record_count": overlap_equivalence_count,
                        "status": "PASS",
                    }
                ]
                if overlap_equivalence_count
                else []
            ),
            {
                "check_id": "activity-account-scope",
                "exception_count": account_scope_mismatches,
                "status": "REVIEW" if account_scope_mismatches else "PASS",
            },
            *([] if flex_only else [tws_check]),
        ],
        "securities": [securities[key] for key in sorted(securities)],
        "transactions": _dedupe(transactions, "transaction"),
    }
    if not flex_only:
        catalog["tws_account_values"] = _dedupe(tws_account_values, "TWS account value")
        catalog["tws_current_positions"] = _dedupe(tws_positions, "TWS position")
        catalog["tws_current_state"] = tws_state
    return catalog


def declared_exclusion(gap: str, scope_count: int) -> str | None:
    """Classify one gap into an authorized exclusion reason, or None.

    Exported at module level so exclusion-removal tests can monkeypatch it
    and prove that each branch is load-bearing.
    """
    if gap == "unmapped_tws_value:086e03b607cedf48":
        return (
            "Non-managed TWS account summary label "
            "(086e03b607cedf48): not in read boundary — "
            "owner ruling 2026-08-14, issue #286"
        )
    if gap == ("Zero API order rows do not prove complete order visibility"):
        return (
            "Order visibility is execution scope — owner ruling 2026-08-14, issue #286"
        )
    if gap == ("Some activity rows have an ambiguous provider-reported account scope"):
        return (
            f"{scope_count} catalog rows with "
            "AMBIGUOUS_REPORTED_ACCOUNT: bounded declared gap "
            "per issue #286 owner adjudication"
        )
    return None


def build_generation(
    spec_path: Path,
) -> tuple[dict[str, Any], GenerationManifest, bytes]:
    """Build one deterministic, partial IBKR candidate without provider access."""

    spec = _load_spec(spec_path)
    spec_schema_version = _integer(spec["schema_version"], "schema_version")
    generation_as_of = _date(spec["as_of_date"], "spec.as_of_date")
    roots = _roots(spec["roots"])
    sources, source_artifacts = _sources(
        spec["sources"], roots, generation_as_of, spec_schema_version
    )
    baseline, baseline_artifact = _baseline(spec["baseline"])
    equivalences = _parse_overlap_equivalences(
        spec.get("declared_overlap_equivalences")
    )
    statements, refresh_accounts, flex_overlap_count = _statements(
        sources, equivalences
    )
    tws_source = _tws_source(sources)
    declared_zero_activity = spec.get("declared_zero_activity_accounts") or []
    declared_zero_activity_raw_ids = frozenset(
        item["raw_account_id"] for item in declared_zero_activity
    )
    crosswalk, proof = _crosswalk(
        statements,
        baseline,
        _integer(spec["minimum_crosswalk_overlap"], "minimum_crosswalk_overlap"),
        declared_zero_activity=declared_zero_activity,
    )
    flex_history_coverage = _flex_history_coverage(
        statements,
        crosswalk,
        frozenset(_parse_general_exclusions(spec.get("declared_general_exclusions"))),
        _parse_non_trading_days(spec.get("declared_non_trading_days")),
    )
    catalog = _normalize(
        statements,
        baseline,
        crosswalk,
        proof,
        refresh_accounts,
        flex_overlap_count,
        tws_source,
        overlap_equivalence_count=sum(len(v) for v in equivalences.values()),
        flex_only=spec_schema_version == FLEX_ONLY_SPEC_SCHEMA_VERSION,
        declared_zero_activity_raw_ids=declared_zero_activity_raw_ids,
        flex_history_coverage=flex_history_coverage,
    )
    catalog_bytes = canonical_json_bytes(catalog)
    catalog_artifact = SourceArtifact(
        artifact_id="normalized/ibkr-catalog.json",
        sha256=hashlib.sha256(catalog_bytes).hexdigest(),
        size_bytes=len(catalog_bytes),
        as_of_date=_date(catalog["as_of_date"], "catalog.as_of_date"),
        schema_name="ibkr-read-catalog",
        schema_version=str(catalog["catalog_schema_version"]),
    )
    spec_hash, spec_size = hash_file(spec_path)
    spec_artifact = SourceArtifact(
        artifact_id="config/ibkr-generation-spec.json",
        sha256=spec_hash,
        size_bytes=spec_size,
        as_of_date=generation_as_of,
        schema_name="ibkr-generation-spec",
        schema_version=str(spec_schema_version),
    )
    observed = [item.report_date for item in statements]
    account_scope_exceptions = next(
        item["exception_count"]
        for item in catalog["reconciliation_checks"]
        if item["check_id"] == "activity-account-scope"
    )
    flex_only = spec_schema_version == FLEX_ONLY_SPEC_SCHEMA_VERSION
    raw_gaps: list[str]
    if flex_only:
        # Flex is the sole authority: the decision reads the Flex coverage alone.
        raw_gaps = [
            *next(
                item
                for item in catalog["fact_coverage"]
                if item["fact_type"] == "FLEX_FINALIZED_HISTORY"
            )["known_gaps"]
        ]
    else:
        tws_coverage = next(
            item
            for item in catalog["fact_coverage"]
            if item["fact_type"] == "TWS_CURRENT_STATE"
        )
        raw_gaps = [
            *flex_history_coverage["known_gaps"],
            *tws_coverage["known_gaps"],
        ]
    if account_scope_exceptions:
        raw_gaps.append(
            "Some activity rows have an ambiguous provider-reported account scope"
        )

    general_exclusions = _parse_general_exclusions(
        spec.get("declared_general_exclusions")
    )
    unobserved = sorted(set(general_exclusions) - set(raw_gaps))
    if unobserved:
        raise IbkrGenerationError(
            "declared general exclusion matches no observed gap: "
            + "; ".join(unobserved)
        )

    def resolve_exclusion(gap: str) -> str | None:
        if gap in general_exclusions:
            return (
                "General history outside the strategy perimeter "
                f"({general_exclusions[gap]}): {gap}"
            )
        return declared_exclusion(gap, account_scope_exceptions)

    undeclared = [gap for gap in raw_gaps if resolve_exclusion(gap) is None]
    if undeclared:
        coverage_status = CoverageStatus.PARTIAL
        known_gaps = tuple(raw_gaps)
    else:
        coverage_status = CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY
        known_gaps = ()

    exclusion_reasons: list[str] = []
    for gap in raw_gaps:
        reason = resolve_exclusion(gap)
        if reason is not None:
            exclusion_reasons.append(reason)

    boundary = "Flex statement account scope per issue dachent/quant_engine #286." + (
        " Declared exclusions: " + "; ".join(exclusion_reasons)
        if exclusion_reasons
        else ""
    )
    if declared_zero_activity:
        decl_entries = [
            f"declared-zero-activity:"
            f"{hashlib.sha256(item['raw_account_id'].encode()).hexdigest()[:16]}"
            f" ({item['provenance']})"
            for item in declared_zero_activity
        ]
        boundary += " Zero-activity accounts: " + "; ".join(decl_entries)

    manifest = GenerationManifest.build(
        as_of_date=generation_as_of,
        adapter=AdapterIdentity("ibkr-read-builder", ADAPTER_VERSION),
        coverage=CoverageClaim(
            status=coverage_status,
            boundary=boundary,
            fact_types=(
                "accounts",
                "cash_flows",
                "corporate_actions",
                "fx",
                "nav",
                "positions",
                "transactions",
                *(() if flex_only else ("tws_current_state",)),
            ),
            observed_start=min(observed),
            observed_end=_date(catalog["as_of_date"], "catalog.as_of_date"),
            known_gaps=tuple(known_gaps),
        ),
        artifacts=(
            *source_artifacts,
            baseline_artifact,
            spec_artifact,
            catalog_artifact,
        ),
        verification=VerificationStatus.VERIFIED,
    )
    return catalog, manifest, catalog_bytes


def _tws_counts(catalog: Mapping[str, Any]) -> dict[str, Any]:
    """TWS count echoes; a Flex-only catalog has none and echoes nothing."""

    if "tws_current_state" not in catalog:
        return {}
    return {
        "tws_account_value_count": len(catalog["tws_account_values"]),
        "tws_position_count": len(catalog["tws_current_positions"]),
        "tws_status": catalog["tws_current_state"]["status"],
    }


def stage_generation_candidate(spec_path: Path, output_root: Path) -> dict[str, Any]:
    catalog, manifest, catalog_bytes = build_generation(spec_path)
    manifest_path = stage_generation(output_root, manifest)
    catalog_path = manifest_path.parent / "ibkr-catalog.json"
    try:
        descriptor = os.open(
            catalog_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
    except FileExistsError:
        if catalog_path.is_symlink() or catalog_path.read_bytes() != catalog_bytes:
            raise GenerationConflictError(
                "generation catalog already contains different evidence"
            )
    else:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(catalog_bytes)
            handle.flush()
            os.fsync(handle.fileno())
    return {
        "account_count": len(catalog["accounts"]),
        "catalog_sha256": hashlib.sha256(catalog_bytes).hexdigest(),
        "corporate_action_count": len(catalog["corporate_actions"]),
        "coverage_status": manifest.coverage.status.value,
        "flow_count": len(catalog["flows"]),
        "fx_count": len(catalog["fx_observations"]),
        "generation_id": manifest.generation_id,
        "nav_count": len(catalog["nav_observations"]),
        "position_count": len(catalog["positions"]),
        "transaction_count": len(catalog["transactions"]),
        **_tws_counts(catalog),
    }


def publish_generation_candidate(
    spec_path: Path, output_root: Path, generation_id: str
) -> dict[str, Any]:
    """Rebuild the exact accepted candidate and atomically publish it."""

    catalog, manifest, catalog_bytes = build_generation(spec_path)
    if manifest.generation_id != generation_id:
        raise IbkrGenerationError("rebuilt generation differs from accepted candidate")
    if manifest.coverage.status is not CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY:
        raise PublicationRejectedError("generation coverage is not complete")
    manifest_path = stage_generation(output_root, manifest)
    catalog_path = manifest_path.parent / "ibkr-catalog.json"
    try:
        descriptor = os.open(
            catalog_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
    except FileExistsError:
        if catalog_path.is_symlink() or catalog_path.read_bytes() != catalog_bytes:
            raise GenerationConflictError(
                "generation catalog already contains different evidence"
            )
    else:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(catalog_bytes)
            handle.flush()
            os.fsync(handle.fileno())
    pointer = publish_generation(output_root, generation_id)
    return {
        "catalog_sha256": hashlib.sha256(catalog_bytes).hexdigest(),
        "coverage_status": manifest.coverage.status.value,
        "generation_id": pointer.generation_id,
        "published": True,
    }
