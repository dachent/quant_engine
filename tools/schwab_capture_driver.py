"""Governed Schwab capture driver: cutoff-close holdings, balances, transactions.

This extends ``tools/schwab_transaction_capture.py`` (transaction paging, WCH
transaction shape) with the two families that tool does not cover, and wraps all
three in one live-read governance gate, one create-only raw staging root, one
hash-bound manifest and an independent verifier.

What it refuses, by design:

* any request outside the read-only catalog or past the request ceiling (no
  approval is needed; an evidence file that is given is still checked);
* holdings whose per-row as-of date differs from the declared cutoff close,
  unless the run carries an explicit exception label (the rows are then labelled
  with their offset);
* a capture outside the one unlabelled mode (the first New York calendar date
  after the cutoff, before 20:00 New York, and before 09:30 when that date is a
  trading day: a Friday cutoff is captured on Saturday); Sunday, Monday
  pre-open, Saturday evening, same-day post-close, pre-close and later captures
  need an explicit exception label;
* any held position (nonzero quantity) whose market value is null, missing or
  not a finite decimal. The older Holdings-V2 normalizer in
  ``quant_engine.schwab`` records such rows as unavailable; this driver does not;
* unknown response shapes, duplicate identities, accounts outside the crosswalk,
  and overwriting any staged file.

Shapes were compared with the preserved real raw evidence under
``dataSchwab`` (the 2026-09-17 Holdings-V2 response, the SPA bundle recorded in
the 2026-07-31 HAR, and the 16 retained historical-balance responses):

* Holdings-V2 is a POST of ``/api/is.Holdings/V1/Holdings/HoldingV2`` (an empty
  ``Schwab-Client-Ids`` header reads every account); the per-row date is
  ``price.priceDate`` (``MM/DD/YYYY``), not a top-level ``priceDate``; the
  cash group also holds one quantity-less summary row per account.
* ``marketValue.val`` equals ``qty.qty * price.price`` and ``price.price`` is the
  provider's last trade (``closePrice`` is the PRIOR close), so it is recorded
  as a provider-quoted value and never as the official close.
* ``balances.historical`` is a GET without a query; the response is
  ``{"histories": {"M/D/YYYY": {"AccountValue": number}}}`` and ends the day
  before the capture date.

What remains UNVERIFIED is listed in ``UNVERIFIED_SHAPES``. The driver fails
closed on anything else. Nothing here is exercised live by the repository tests.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from quant_engine.core import strict_json_loads
from quant_engine.web_contracts import SCHWAB_CONTRACT


# ``tools/schwab_transaction_capture.py`` is outside the strict mypy list (it
# carries pre-existing strict errors) and must stay byte-for-byte unchanged, so
# it is loaded by name here: a static import would pull its errors into this
# module's type check. Only its public API is used.
_TRANSACTION_CAPTURE: Any = importlib.import_module("schwab_transaction_capture")
SchwabCaptureError: type[ValueError] = _TRANSACTION_CAPTURE.SchwabCaptureError


class TargetLike(Protocol):
    """One retained account: ``schwab_transaction_capture.AccountTarget``."""

    @property
    def internal_account_id(self) -> str: ...

    @property
    def provider_account_id(self) -> str: ...

    @property
    def provider_account_nickname(self) -> str: ...


DRIVER_VERSION = "1"
SCHEMA_VERSION = 1
NORMALIZER_VERSION = "schwab-capture-normalizer-1"
CLOSE_TIME_ZONE = "America/New_York"
CLOSE_LOCAL_TIME = time(16, 0)
OPEN_LOCAL_TIME = time(9, 30)
TERMS_VERSION = "schwab-live-read-terms-v1"
TERMS_TEXT = (
    "Schwab live reads require one current, reviewed, single-use approval; "
    "read-only requests named exactly in scope; the declared cutoff; a "
    "zero-retry transport; and a durable pre-network request reservation."
)
TERMS_SHA256 = hashlib.sha256(TERMS_TEXT.encode("utf-8")).hexdigest()
HOLDINGS_V2_PATH = "/api/is.Holdings/V1/Holdings/HoldingV2"
MARKET_VALUE_BASIS = "PROVIDER_QUOTED_QTY_TIMES_PRICE_NOT_OFFICIAL_CLOSE"
UNVERIFIED_SHAPES = (
    "holdings.v2 request body: key names are in the SPA bundle, the subset the "
    "service requires was not retained",
    "holdings.v2 empty Schwab-Client-Ids scoping of the all-accounts POST",
    "balances.historical last series date for a capture taken near midnight New York",
    "holdings.v2 security groups other than Equity, ETF and Cash",
)
_HOLDINGS_BODY_KEYS = frozenset(
    {
        "entitlement",
        "featureFlags",
        "ff",
        "fs",
        "fetchSettings",
        "groupByCallPut",
        "groupBySecurityType",
        "groupByStrategy",
        "groupByUnderlying",
        "isExtendedPricing",
        "isNWE",
        "selectedColumns",
        "sortSettings",
    }
)
_MAX_BODY_BYTES = 4096

_MAX_EVIDENCE_BYTES = 64 * 1024
_MAX_REQUESTS = 10_000
_ACCOUNT_ID = re.compile(r"account-[0-9a-f]{16}\Z")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,79}\Z")
_LABEL = re.compile(r"[A-Z][A-Z0-9_]{5,63}\Z")
_SAFE_PATH = re.compile(r"/api/[A-Za-z0-9._/-]{1,200}\Z")
_SAFE_QUERY_VALUE = re.compile(r"[A-Za-z0-9._:/-]{0,64}\Z")
_SAFE_QUERY_KEY = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,40}\Z")
_FORBIDDEN_PATH_WORDS = (
    "order",
    "cancel",
    "transfer",
    "payment",
    "bill",
    "place",
    "replace",
    "withdraw",
    "wire",
)
_REVIEW_REFERENCE = re.compile(
    r"https://github\.com/dachent/quant_engine/issues/[1-9][0-9]*#issuecomment-[1-9][0-9]*\Z"
)
_OBSERVED_HEADER_NAMES = (
    "authorization",
    "correlatorid",
    "schwab-channelcode",
    "schwab-client-appid",
    "schwab-client-channel",
    "schwab-client-correlid",
    "schwab-clientapp-name",
    "schwab-env",
    "schwab-environment",
    "schwab-resource-version",
)
_SWEEP_GROUP_KINDS = {
    ("equity", 1): "position",
    ("etf", 2): "position",
    ("cash", 9): "cash",
}
_MISSING_TEXT = frozenset({"", "--", "N/A"})


class DriverError(ValueError):
    """Governance, shape, as-of or integrity rule violated; no value is echoed."""


class GovernanceError(DriverError):
    """Live-read governance evidence is absent, invalid, consumed or exhausted."""


# --------------------------------------------------------------------------- #
# Catalog of approved reads
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CatalogEntry:
    capability: str
    method: str
    path: str | None
    route_status: str
    safety_class: str = "read_only"

    def row(self) -> dict[str, object]:
        return {
            "capability": self.capability,
            "method": self.method,
            "path": self.path,
            "route_status": self.route_status,
            "safety_class": self.safety_class,
        }


def _contract_path(capability: str) -> str:
    for endpoint in SCHWAB_CONTRACT.endpoints:
        if endpoint.capability == capability:
            return str(endpoint.path)
    raise DriverError("reviewed Schwab contract no longer names the capability")


def catalog() -> tuple[CatalogEntry, ...]:
    """The only reads the driver can be approved for, in a fixed order."""

    return (
        CatalogEntry(
            "balances.historical",
            "GET",
            _contract_path("balances.historical"),
            "CONFIRMED_PATH_NO_QUERY",
        ),
        CatalogEntry(
            "holdings.v2",
            "POST",
            HOLDINGS_V2_PATH,
            "CONFIRMED_PATH_METHOD_BODY_UNVERIFIED",
        ),
        CatalogEntry(
            "transactions.history",
            "POST",
            _contract_path("transactions.history"),
            "REVIEWED_CONTRACT",
        ),
    )


def catalog_sha256() -> str:
    return hashlib.sha256(_canonical([entry.row() for entry in catalog()])).hexdigest()


def _canonical(value: object) -> bytes:
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    ).encode("utf-8")


def _sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


# --------------------------------------------------------------------------- #
# Cutoff and as-of semantics
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Cutoff:
    """The declared cutoff close: ``as_of_date`` at 16:00 New York."""

    as_of_date: date

    @property
    def close_utc(self) -> datetime:
        local = datetime.combine(
            self.as_of_date, CLOSE_LOCAL_TIME, tzinfo=ZoneInfo(CLOSE_TIME_ZONE)
        )
        return local.astimezone(timezone.utc)

    def to_dict(self) -> dict[str, object]:
        return {
            "as_of_date": self.as_of_date.isoformat(),
            "close_time_zone": CLOSE_TIME_ZONE,
            "close_utc": self.close_utc.isoformat(),
        }


def parse_cutoff(value: object) -> Cutoff:
    if not isinstance(value, str):
        raise DriverError("cutoff date must be ISO text")
    try:
        return Cutoff(date.fromisoformat(value))
    except ValueError as exc:
        raise DriverError("cutoff date must be an ISO date") from exc


def _aware_utc(value: object, name: str) -> datetime:
    if not isinstance(value, str):
        raise DriverError(f"{name} must be an RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DriverError(f"{name} must be an RFC3339 timestamp") from exc
    if parsed.tzinfo is None:
        raise DriverError(f"{name} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _label(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or _LABEL.fullmatch(value) is None:
        raise DriverError("exception label must be an upper-case token")
    return value


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""

    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    el = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * el) // 451
    month = (h + el - 7 * m + 114) // 31
    day = (h + el - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> date:
    """The nth (1-based) weekday of a month; nth -1 is the last."""

    if nth > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))
    following = date(year + (month == 12), month % 12 + 1, 1)
    last = following - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def nyse_holidays(year: int) -> frozenset[date]:
    """Regular NYSE full-day closures of one year (ad hoc closures are not modelled)."""

    days = {
        _nth_weekday(year, 1, 0, 3),
        _nth_weekday(year, 2, 0, 3),
        _easter(year) - timedelta(days=2),
        _nth_weekday(year, 5, 0, -1),
        _observed(date(year, 7, 4)),
        _nth_weekday(year, 9, 0, 1),
        _nth_weekday(year, 11, 3, 4),
        _observed(date(year, 12, 25)),
    }
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # a Saturday New Year is not observed on Friday
        days.add(_observed(new_year))
    if year >= 2022:
        days.add(_observed(date(year, 6, 19)))
    return frozenset(days)


def is_trading_day(day: date) -> bool:
    return day.weekday() < 5 and day not in nyse_holidays(day.year)


def next_trading_day(day: date) -> date:
    """The first trading day strictly after ``day``."""

    candidate = day + timedelta(days=1)
    while not is_trading_day(candidate):
        candidate += timedelta(days=1)
    return candidate


MODE_NEXT_SESSION = "NEXT_SESSION_PRE_OPEN"
MODE_SAME_DAY = "SAME_DAY_POST_CLOSE"
MODE_BEFORE_CLOSE = "BEFORE_CLOSE"
MODE_OUTSIDE = "OUTSIDE_STANDARD_WINDOW"
# Any capture after the first date following the cutoff close: the account is rolled back to the
# cutoff close from its own transactions (tools/schwab_rollback.py), so no label is needed.
MODE_LATE = "LATER_DAY_ROLLED_BACK"
WINDOW_END_LOCAL_TIME = time(20, 0)


@dataclass(frozen=True)
class CaptureTiming:
    """Capture time against the declared close; recorded on every output."""

    captured_at: datetime
    cutoff: Cutoff
    lag_hours: Decimal
    capture_date_utc: date
    capture_date_new_york: date
    mode: str
    next_session_open_utc: datetime

    def to_dict(self) -> dict[str, object]:
        return {
            "capture_date_new_york": self.capture_date_new_york.isoformat(),
            "capture_date_utc": self.capture_date_utc.isoformat(),
            "capture_lag_hours": format(self.lag_hours, "f"),
            "capture_mode": self.mode,
            "captured_at_utc": self.captured_at.isoformat(),
            "next_session_open_utc": self.next_session_open_utc.isoformat(),
        }


def assess_timing(
    captured_at: datetime,
    cutoff: Cutoff,
    *,
    exception_label: str | None,
) -> CaptureTiming:
    """Classify a capture against the cutoff close and the first date after it.

    A capture is classified, not refused: the first New York date after the cutoff, before 20:00
    New York and (on a trading day) before 09:30, is MODE_NEXT_SESSION; a capture before the close
    (MODE_BEFORE_CLOSE) or on the cutoff date itself (MODE_SAME_DAY) is refused unless it carries the
    approved exception label; any later date is MODE_LATE (rolled back to the cutoff close from the
    account's own transactions), which needs no label.
    """

    if captured_at.tzinfo is None:
        raise DriverError("capture time must be timezone-aware")
    captured = captured_at.astimezone(timezone.utc)
    new_york = ZoneInfo(CLOSE_TIME_ZONE)
    capture_day = captured.astimezone(new_york).date()
    next_open = datetime.combine(
        next_trading_day(cutoff.as_of_date), OPEN_LOCAL_TIME, tzinfo=new_york
    ).astimezone(timezone.utc)
    first_next = cutoff.as_of_date + timedelta(days=1)
    window_end = datetime.combine(
        first_next, WINDOW_END_LOCAL_TIME, tzinfo=new_york
    ).astimezone(timezone.utc)
    if captured < cutoff.close_utc:
        mode = MODE_BEFORE_CLOSE
    elif capture_day == cutoff.as_of_date:
        mode = MODE_SAME_DAY
    elif (
        capture_day == first_next
        and captured < window_end
        and (not is_trading_day(first_next) or captured < next_open)
    ):
        mode = MODE_NEXT_SESSION
    else:
        mode = MODE_LATE
    lag = Decimal((captured - cutoff.close_utc).total_seconds()) / Decimal(3600)
    timing = CaptureTiming(
        captured_at=captured,
        cutoff=cutoff,
        lag_hours=lag.quantize(Decimal("0.01")),
        capture_date_utc=captured.date(),
        capture_date_new_york=capture_day,
        mode=mode,
        next_session_open_utc=next_open,
    )
    if exception_label is None:
        if not is_trading_day(cutoff.as_of_date):
            raise DriverError("cutoff date is not a trading day")
        if mode == MODE_BEFORE_CLOSE:
            raise DriverError(
                "capture precedes the declared cutoff close: the closing data of "
                "the cutoff day does not exist yet"
            )
        if mode == MODE_SAME_DAY:
            raise DriverError(
                "same-day capture: the balance history ends the day before the "
                "capture, so the cutoff-day balance row is not available yet; "
                "capture on a later day; a same-day capture needs an approved "
                "exception label"
            )
    return timing


# --------------------------------------------------------------------------- #
# Crosswalk
# --------------------------------------------------------------------------- #


def parse_crosswalk(document: object) -> dict[str, str]:
    """External provider id to internal account id; exact and one-to-one."""

    rows: object = document
    if isinstance(document, dict):
        rows = document.get("crosswalk")
    if not isinstance(rows, list) or not rows:
        raise DriverError("crosswalk must be a nonempty list")
    result: dict[str, str] = {}
    for item in rows:
        if not isinstance(item, dict):
            raise DriverError("crosswalk entries must be objects")
        external = item.get("external_account_id")
        internal = item.get("internal_account_id")
        if (
            not isinstance(external, str)
            or not external.strip()
            or external == "[REDACTED]"
            or not isinstance(internal, str)
            or _ACCOUNT_ID.fullmatch(internal) is None
        ):
            raise DriverError("crosswalk entry is invalid")
        if external in result:
            raise DriverError("crosswalk external account is duplicated")
        result[external] = internal
    if len(set(result.values())) != len(result):
        raise DriverError("crosswalk is not one-to-one")
    return result


# --------------------------------------------------------------------------- #
# Normalizers
# --------------------------------------------------------------------------- #


def _decimal_or_none(value: object) -> Decimal | None:
    if isinstance(value, bool):
        raise DriverError("numeric field has a boolean value")
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if text in _MISSING_TEXT:
            return None
        text = text.replace("$", "").replace(",", "")
        if text.startswith("(") and text.endswith(")"):
            text = f"-{text[1:-1]}"
    elif isinstance(value, (int, float)):
        text = str(value)
    else:
        raise DriverError("numeric field has an unsupported type")
    try:
        parsed = Decimal(text)
    except InvalidOperation as exc:
        raise DriverError("numeric field is not decimal") from exc
    if not parsed.is_finite():
        raise DriverError("numeric field is not finite")
    return parsed


def _dec_text(value: Decimal) -> str:
    return format(value, "f")


def _object(value: object, name: str) -> dict[str, Any]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise DriverError(f"{name} must be an object")
    return value


def _objects(value: object, name: str) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise DriverError(f"{name} must be a list")
    return [_object(item, name) for item in value]


def _text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DriverError(f"{name} must be nonempty text")
    return value.strip()


def _provider_date(value: object, name: str) -> date:
    text = _text(value, name)
    for pattern in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    shape = re.sub(r"[0-9]", "9", re.sub(r"[A-Za-z]{4,}", "word", text))[:40]
    raise DriverError(f"{name} has an unsupported date format (shape {shape!r})")


def _as_of_fields(
    as_of: date, cutoff: Cutoff, exception_label: str | None, *, late: bool = False
) -> dict[str, object]:
    offset = (as_of - cutoff.as_of_date).days
    if offset != 0 and exception_label is None and not late:
        raise DriverError("as-of date differs from the declared cutoff close")
    return {
        "as_of_date": as_of.isoformat(),
        "as_of_exception_label": exception_label if offset != 0 else None,
        "as_of_offset_days": offset,
    }


def _as_of_basis(timing: CaptureTiming) -> str:
    return {
        MODE_NEXT_SESSION: "CAPTURED_AFTER_CLOSE_BEFORE_NEXT_SESSION_OPEN",
        MODE_SAME_DAY: "CAPTURED_SAME_DAY_AFTER_CLOSE_LABELLED",
        MODE_LATE: "CAPTURED_LATER_DAY_ROLLED_BACK_TO_CUTOFF",
    }.get(timing.mode, "CAPTURED_OUTSIDE_STANDARD_WINDOW_LABELLED")


def _row_key(item: Mapping[str, object]) -> tuple[str, str]:
    return (str(item["account_id"]), str(item["symbol"]))


def _quoted_at(value: object) -> str | None:
    """The provider's quote instant (``tradeTimeMs``, epoch milliseconds)."""

    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise DriverError("holdings quote time is not epoch milliseconds")
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat()


def normalize_holdings(
    raw: object,
    *,
    crosswalk: Mapping[str, str],
    cutoff: Cutoff,
    captured_at: datetime,
    exception_label: str | None = None,
) -> dict[str, object]:
    """Normalize one Holdings-V2 response; refuse null value on held positions."""

    label = _label(exception_label)
    timing = assess_timing(captured_at, cutoff, exception_label=label)
    payload = _object(raw, "holdings response")
    seen_accounts: set[str] = set()
    identities: set[tuple[str, str]] = set()
    positions: list[dict[str, object]] = []
    sweeps: list[dict[str, object]] = []
    cash_balances: list[dict[str, object]] = []
    zero_quantity_rows = 0
    refusals: dict[str, int] = {}

    def refuse(reason: str) -> None:
        refusals[reason] = refusals.get(reason, 0) + 1

    for account in _objects(payload.get("accounts"), "holdings accounts"):
        external = _text(account.get("accountId"), "holdings account")
        if external not in crosswalk:
            raise DriverError("holdings account is outside the crosswalk")
        if external in seen_accounts:
            raise DriverError("holdings account is duplicated")
        seen_accounts.add(external)
        internal = crosswalk[external]
        for group in _objects(account.get("groupedPositions"), "holdings groups"):
            group_type = group.get("securityType")
            if isinstance(group_type, bool) or not isinstance(group_type, int):
                raise DriverError("holdings group is unsupported")
            kind = _SWEEP_GROUP_KINDS.get(
                (_text(group.get("groupName"), "holdings group").casefold(), group_type)
            )
            if kind is None:
                raise DriverError("holdings group is unsupported")
            for row in _objects(group.get("holdingsRows"), "holdings rows"):
                if kind == "cash" and "qty" not in row and row.get("rowType") == 3:
                    # The provider's per-account cash-and-cash-investments summary
                    # row carries no quantity, price or date: it is a balance, not
                    # a position (preserved 2026-09-17 bytes: one per account).
                    if any(item["account_id"] == internal for item in cash_balances):
                        raise DriverError("holdings cash summary is duplicated")
                    cash_value = _decimal_or_none(
                        _object(row.get("marketValue"), "holdings cash value").get(
                            "val"
                        )
                    )
                    if cash_value is None:
                        refuse("cash_balance_missing")
                        continue
                    cash_balances.append(
                        {
                            "account_id": internal,
                            "cash_investments_usd": _dec_text(cash_value),
                        }
                    )
                    continue
                symbol_value = row.get("dataSymbol")
                if not isinstance(symbol_value, str) or not symbol_value.strip():
                    symbol_value = _object(row.get("symbol"), "holdings symbol").get(
                        "symbol"
                    )
                symbol = _text(symbol_value, "holdings symbol")
                identity = (internal, symbol)
                if identity in identities:
                    raise DriverError("holdings identity is duplicated")
                identities.add(identity)
                quantity = _decimal_or_none(
                    _object(row.get("qty"), "holdings quantity").get("qty")
                )
                if quantity is None:
                    refuse("quantity_missing")
                    continue
                if quantity == 0:
                    zero_quantity_rows += 1
                    continue
                value_object = row.get("marketValue")
                market_value = _decimal_or_none(
                    _object(value_object, "holdings market value").get("val")
                    if value_object is not None
                    else None
                )
                if market_value is None:
                    refuse("market_value_null_for_held_position")
                    continue
                price_object = row.get("price")
                if (
                    price_object is None
                    or _object(price_object, "holdings price").get("priceDate") is None
                ):
                    refuse("as_of_missing")
                    continue
                price_fields = _object(price_object, "holdings price")
                as_of = _provider_date(
                    price_fields.get("priceDate"), "holdings price date"
                )
                price = _decimal_or_none(price_fields.get("price"))
                if price is None:
                    refuse("price_missing")
                    continue
                if abs(market_value - quantity * price) > Decimal("0.01"):
                    # Confirmed in the preserved bytes for every priced row: the
                    # value is quantity times the quoted price. A row that breaks
                    # that relation is a shape this driver has not seen.
                    refuse("market_value_differs_from_quantity_times_price")
                    continue
                try:
                    as_of_fields = _as_of_fields(
                        as_of, cutoff, label, late=timing.mode == MODE_LATE
                    )
                except DriverError:
                    refuse("as_of_differs_from_cutoff_close")
                    continue
                cost_object = row.get("costBasis")
                cost = (
                    _decimal_or_none(
                        _object(cost_object, "holdings cost basis").get("cstBasis")
                    )
                    if cost_object is not None
                    else None
                )
                record: dict[str, object] = {
                    "account_id": internal,
                    "cost_basis_usd": None if cost is None else _dec_text(cost),
                    "market_value_usd": _dec_text(market_value),
                    "price_usd": _dec_text(price),
                    "quantity": _dec_text(quantity),
                    "quoted_at_utc": _quoted_at(row.get("tradeTimeMs")),
                    "symbol": symbol,
                    **as_of_fields,
                }
                record["record_id"] = (
                    "position-"
                    + _sha256(
                        _canonical(
                            {
                                "account_id": internal,
                                "as_of_date": as_of.isoformat(),
                                "symbol": symbol,
                            }
                        )
                    )[:24]
                )
                (positions if kind == "position" else sweeps).append(record)
    if refusals:
        raise DriverError(
            "holdings refused: "
            + ", ".join(
                f"{reason}={count}" for reason, count in sorted(refusals.items())
            )
        )
    if seen_accounts != set(crosswalk):
        raise DriverError("holdings account scope differs from the crosswalk")
    if not positions:
        raise DriverError("holdings response contains no held positions")
    positions.sort(key=_row_key)
    sweeps.sort(key=_row_key)
    cash_balances.sort(key=lambda item: str(item["account_id"]))
    return {
        "accounts": sorted(set(crosswalk.values())),
        "as_of_basis": _as_of_basis(timing),
        "capture": timing.to_dict(),
        "cash_balances": cash_balances,
        "cutoff": cutoff.to_dict(),
        "exception_label": label,
        "market_value_basis": MARKET_VALUE_BASIS,
        "normalizer_version": NORMALIZER_VERSION,
        "positions": positions,
        "provider": "SCHWAB",
        "schema_name": "schwab-capture-positions",
        "schema_version": SCHEMA_VERSION,
        "sweep_vehicles": sweeps,
        "unverified_shapes": list(UNVERIFIED_SHAPES),
        "zero_quantity_rows_omitted": zero_quantity_rows,
    }


def parse_balance_history(document: object) -> dict[date, Decimal]:
    """Parse one ``balances.historical`` response into calendar date to value.

    Confirmed shape (16 retained responses): the only top-level key is
    ``histories``; each key is an ``M/D/YYYY`` date and each value is exactly
    ``{"AccountValue": <number>}``. Anything else is refused.
    """

    root = _object(document, "balance response")
    if set(root) != {"histories"}:
        raise DriverError("balance response has an unexpected field set")
    histories = _object(root["histories"], "balance histories")
    observed: dict[date, Decimal] = {}
    for key, item in histories.items():
        try:
            day = datetime.strptime(key, "%m/%d/%Y").date()
        except ValueError as exc:
            raise DriverError("balance date is not M/D/YYYY") from exc
        row = _object(item, "balance row")
        if set(row) != {"AccountValue"}:
            raise DriverError("balance row has an unexpected field set")
        raw_value = row["AccountValue"]
        if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
            raise DriverError("balance value is not a number")
        value = _decimal_or_none(raw_value)
        if value is None:
            raise DriverError("balance value is null")
        if day in observed and observed[day] != value:
            raise DriverError("balance date is conflicting")
        observed[day] = value
    if not observed:
        raise DriverError("balance response has no rows")
    return observed


def normalize_balances(
    raw_by_account: Mapping[str, object],
    *,
    cutoff: Cutoff,
    timing: CaptureTiming,
    exception_label: str | None = None,
) -> dict[str, object]:
    """Select the cutoff-dated balance per account (response shape UNVERIFIED)."""

    label = _label(exception_label)
    rows: list[dict[str, object]] = []
    for internal in sorted(raw_by_account):
        if _ACCOUNT_ID.fullmatch(internal) is None:
            raise DriverError("balance account id is invalid")
        observed = parse_balance_history(raw_by_account[internal])
        selected = cutoff.as_of_date if cutoff.as_of_date in observed else max(observed)
        rows.append(
            {
                "account_id": internal,
                "account_value_usd": _dec_text(observed[selected]),
                "series_last_date": max(observed).isoformat(),
                **_as_of_fields(selected, cutoff, label, late=timing.mode == MODE_LATE),
            }
        )
    if not rows:
        raise DriverError("no balance responses were supplied")
    return {
        "balances": rows,
        "capture": timing.to_dict(),
        "cutoff": cutoff.to_dict(),
        "exception_label": label,
        "normalizer_version": NORMALIZER_VERSION,
        "provider": "SCHWAB",
        "schema_name": "schwab-capture-balances",
        "schema_version": SCHEMA_VERSION,
        "unverified_shapes": list(UNVERIFIED_SHAPES),
    }


# --------------------------------------------------------------------------- #
# Governance gate (mirrors the Matrixport live-read gate)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ApprovedRequest:
    capability: str
    method: str
    path: str
    query: Mapping[str, str]
    body: Mapping[str, object] | None = None


@dataclass
class LiveReadGovernance:
    """A consumed, single-use attestation with a pre-network reservation."""

    receipt_path: Path
    evidence_sha256: str
    cutoff: Cutoff
    exception_label: str | None
    account_count: int
    requests: tuple[ApprovedRequest, ...]
    max_requests: int
    review: dict[str, str]
    _used: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def request_for(self, capability: str) -> ApprovedRequest:
        for item in self.requests:
            if item.capability == capability:
                return item
        raise GovernanceError("capability is not approved by live-read scope")

    def reserve(self, method: str, path: str) -> None:
        """Durably record one request before any network I/O is attempted."""

        with self._lock:
            if not any(
                item.method == method and item.path == path for item in self.requests
            ):
                raise GovernanceError("request is not approved by live-read scope")
            if self._used >= self.max_requests:
                raise GovernanceError("live-read request budget is exhausted")
            self._used += 1
            _durable_replace(
                self.receipt_path,
                _canonical(
                    {
                        "evidence_sha256": self.evidence_sha256,
                        "max_requests": self.max_requests,
                        "retry_count": 0,
                        "schema_version": SCHEMA_VERSION,
                        "used_requests": self._used,
                    }
                ),
            )

    @property
    def used_requests(self) -> int:
        return self._used


def _durable_replace(path: Path, payload: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise GovernanceError("live-read receipt could not be durably updated") from exc
    finally:
        temporary.unlink(missing_ok=True)


def _strict_keys(value: dict[str, Any], keys: set[str], name: str) -> None:
    if set(value) != keys:
        raise GovernanceError(f"governance {name} has an invalid field set")


def _json_safe(value: object, depth: int = 0) -> bool:
    if depth > 3:
        return False
    if value is None or isinstance(value, (bool, int)):
        return True
    if isinstance(value, str):
        return len(value) <= 200
    if isinstance(value, list):
        return len(value) <= 64 and all(_json_safe(item, depth + 1) for item in value)
    if isinstance(value, dict):
        return len(value) <= 32 and all(
            isinstance(key, str) and len(key) <= 64 and _json_safe(item, depth + 1)
            for key, item in value.items()
        )
    return False


def _parse_body(capability: str, value: object) -> dict[str, object] | None:
    """The only request body the driver does not build itself: holdings.v2."""

    if capability != "holdings.v2":
        if value is not None:
            raise GovernanceError("governance scope body is only for holdings.v2")
        return None
    if not isinstance(value, dict) or not value:
        raise GovernanceError("governance holdings.v2 body must be a nonempty object")
    if not set(value) <= _HOLDINGS_BODY_KEYS or not _json_safe(value):
        raise GovernanceError(
            "governance holdings.v2 body is outside the reviewed keys"
        )
    if len(_canonical(value)) > _MAX_BODY_BYTES:
        raise GovernanceError("governance holdings.v2 body is too large")
    return dict(value)


def _parse_requests(value: object) -> tuple[ApprovedRequest, ...]:
    entries = {entry.capability: entry for entry in catalog()}
    approved: list[ApprovedRequest] = []
    seen: set[str] = set()
    if not isinstance(value, list):
        raise GovernanceError("governance scope.requests must be a list")
    for item in value:
        row = _object(item, "scope request")
        _strict_keys(
            row, {"body", "capability", "method", "path", "query"}, "scope request"
        )
        capability = row["capability"]
        entry = entries.get(capability) if isinstance(capability, str) else None
        if entry is None or capability in seen:
            raise GovernanceError("governance scope names an unknown or repeated read")
        seen.add(str(capability))
        method, path = row["method"], row["path"]
        if method != entry.method or entry.safety_class != "read_only":
            raise GovernanceError("governance scope method is not the catalog method")
        if not isinstance(path, str) or _SAFE_PATH.fullmatch(path) is None:
            raise GovernanceError("governance scope path is invalid")
        if ".." in path:
            raise GovernanceError("governance scope path is invalid")
        if entry.path is not None:
            if path != entry.path:
                raise GovernanceError("governance scope path differs from the catalog")
        elif any(word in path.casefold() for word in _FORBIDDEN_PATH_WORDS):
            raise GovernanceError("governance scope path is not a read-only route")
        query = _object(row["query"], "scope query")
        if len(query) > 8 or not all(
            _SAFE_QUERY_KEY.fullmatch(k)
            and isinstance(v, str)
            and _SAFE_QUERY_VALUE.fullmatch(v)
            for k, v in query.items()
        ):
            raise GovernanceError("governance scope query is invalid")
        if method == "POST" and query:
            raise GovernanceError("governance scope POST carries no query")
        if capability == "balances.historical" and query:
            raise GovernanceError("governance scope balances.historical has no query")
        approved.append(
            ApprovedRequest(
                str(capability),
                str(method),
                path,
                dict(query),
                _parse_body(str(capability), row["body"]),
            )
        )
    if seen != set(entries):
        raise GovernanceError("governance scope must name every catalog read")
    return tuple(sorted(approved, key=lambda item: item.capability))


def _catalog_requests(holdings_body: Mapping[str, object]) -> list[dict[str, object]]:
    """Every catalog read, as the rows ``_parse_requests`` checks."""

    return [
        {
            "body": dict(holdings_body) if entry.capability == "holdings.v2" else None,
            "capability": entry.capability,
            "method": entry.method,
            "path": entry.path,
            "query": {},
        }
        for entry in sorted(catalog(), key=lambda item: item.capability)
    ]


@dataclass(frozen=True)
class ValidatedEvidence:
    evidence_sha256: str
    cutoff: Cutoff
    exception_label: str | None
    account_count: int
    requests: tuple[ApprovedRequest, ...]
    max_requests: int
    review: dict[str, str]
    issued_at: datetime
    expires_at: datetime


def validate_evidence(
    evidence_path: Path, *, now: Callable[[], datetime] | None = None
) -> ValidatedEvidence:
    """Every authorization check, with no receipt written (the offline verify)."""

    if not evidence_path.is_file() or evidence_path.is_symlink():
        raise GovernanceError("live-read governance evidence file is required")
    try:
        payload = evidence_path.read_bytes()
    except OSError as exc:
        raise GovernanceError("live-read governance evidence cannot be read") from exc
    if not payload or len(payload) > _MAX_EVIDENCE_BYTES:
        raise GovernanceError("live-read governance evidence has an invalid size")
    try:
        root = _object(
            strict_json_loads(payload, label="governance evidence"), "evidence"
        )
    except Exception as exc:
        raise GovernanceError(
            "live-read governance evidence must be strict JSON"
        ) from exc
    _strict_keys(
        root,
        {
            "authority",
            "catalog",
            "cutoff",
            "exception_label",
            "metering",
            "operation",
            "review",
            "schema_version",
            "scope",
            "terms",
        },
        "evidence",
    )
    if root["schema_version"] != SCHEMA_VERSION or root["operation"] != "capture":
        raise GovernanceError("unsupported live-read governance operation")
    try:
        cutoff_row = _object(root["cutoff"], "cutoff")
        _strict_keys(cutoff_row, {"as_of_date", "close_time_zone"}, "cutoff")
        if cutoff_row["close_time_zone"] != CLOSE_TIME_ZONE:
            raise GovernanceError("governance close time zone is unsupported")
        cutoff = parse_cutoff(cutoff_row["as_of_date"])
        label = _label(root["exception_label"])
    except GovernanceError:
        raise
    except DriverError as exc:
        raise GovernanceError(str(exc)) from exc
    scope = _object(root["scope"], "scope")
    _strict_keys(scope, {"account_count", "requests"}, "scope")
    account_count = scope["account_count"]
    if isinstance(account_count, bool) or not isinstance(account_count, int):
        raise GovernanceError("governance account_count must be an integer")
    if not 1 <= account_count <= 64:
        raise GovernanceError("governance account_count is out of range")
    requests = _parse_requests(scope["requests"])
    review = _object(root["review"], "review")
    _strict_keys(review, {"identity", "reference"}, "review")
    identity, reference = review["identity"], review["reference"]
    if (
        not isinstance(identity, str)
        or not identity.strip()
        or not isinstance(reference, str)
        or _REVIEW_REFERENCE.fullmatch(reference) is None
    ):
        raise GovernanceError("governance review is invalid")
    authority = _object(root["authority"], "authority")
    _strict_keys(authority, {"expires_at", "issued_at", "status"}, "authority")
    if authority["status"] != "CURRENT":
        raise GovernanceError("live-read authority is not CURRENT")
    try:
        issued = _aware_utc(authority["issued_at"], "authority issued_at")
        expires = _aware_utc(authority["expires_at"], "authority expires_at")
    except DriverError as exc:
        raise GovernanceError(str(exc)) from exc
    current = (now or (lambda: datetime.now(timezone.utc)))().astimezone(timezone.utc)
    if issued > current:
        raise GovernanceError("live-read authority is not yet current")
    if expires <= current:
        raise GovernanceError("live-read authority is expired")
    terms = _object(root["terms"], "terms")
    _strict_keys(terms, {"sha256", "version"}, "terms")
    if terms["version"] != TERMS_VERSION or terms["sha256"] != TERMS_SHA256:
        raise GovernanceError("live-read governance terms do not match accepted terms")
    catalog_row = _object(root["catalog"], "catalog")
    _strict_keys(catalog_row, {"sha256"}, "catalog")
    if catalog_row["sha256"] != catalog_sha256():
        raise GovernanceError("live-read governance catalog does not match this driver")
    metering = _object(root["metering"], "metering")
    _strict_keys(metering, {"max_requests", "retry_count"}, "metering")
    max_requests = metering["max_requests"]
    if isinstance(max_requests, bool) or not isinstance(max_requests, int):
        raise GovernanceError("governance max_requests must be an integer")
    if not 1 <= max_requests <= _MAX_REQUESTS or metering["retry_count"] != 0:
        raise GovernanceError("governance metering is outside the allowed range")
    return ValidatedEvidence(
        evidence_sha256=_sha256(payload),
        cutoff=cutoff,
        exception_label=label,
        account_count=account_count,
        requests=requests,
        max_requests=max_requests,
        review={"identity": identity.strip(), "reference": reference},
        issued_at=issued,
        expires_at=expires,
    )


def capture_limits(
    *,
    cutoff: Cutoff,
    account_count: int,
    holdings_body: Mapping[str, object],
    run_id: str,
    exception_label: str | None = None,
) -> ValidatedEvidence:
    """The limits of a capture nobody had to approve (owner, 2026-12-20).

    The scope is the read-only catalog and the holdings body is the page's own,
    held to the same key and size rules as a reviewed one. ``run_id`` makes the
    receipt of each run its own.
    """

    requests = _catalog_requests(holdings_body)
    current = datetime.now(timezone.utc)
    record = {
        "account_count": account_count,
        "catalog_sha256": catalog_sha256(),
        "cutoff": cutoff.to_dict(),
        "exception_label": _label(exception_label),
        "max_requests": _MAX_REQUESTS,
        "requests": requests,
        "run_id": run_id,
        "started_at": current.isoformat(),
    }
    return ValidatedEvidence(
        evidence_sha256=_sha256(_canonical(record)),
        cutoff=cutoff,
        exception_label=_label(exception_label),
        account_count=account_count,
        requests=_parse_requests(requests),
        max_requests=_MAX_REQUESTS,
        review={},
        issued_at=current,
        expires_at=current,
    )


def authorize_live_read(
    evidence_path: Path,
    *,
    receipt_root: Path,
    now: Callable[[], datetime] | None = None,
) -> LiveReadGovernance:
    """Validate and consume one operator-supplied attestation (single use)."""

    return open_receipt(validate_evidence(evidence_path, now=now), receipt_root)


def open_receipt(checked: ValidatedEvidence, receipt_root: Path) -> LiveReadGovernance:
    """Create the durable request receipt of one capture; it is never reused."""

    evidence_sha256, max_requests = checked.evidence_sha256, checked.max_requests
    receipt_root.mkdir(parents=True, exist_ok=True)
    receipt_path = receipt_root / f"{evidence_sha256}.json"
    try:
        descriptor = os.open(receipt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(
                _canonical(
                    {
                        "evidence_sha256": evidence_sha256,
                        "max_requests": max_requests,
                        "retry_count": 0,
                        "schema_version": SCHEMA_VERSION,
                        "used_requests": 0,
                    }
                )
            )
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise GovernanceError(
            "live-read governance evidence is already consumed"
        ) from exc
    except OSError as exc:
        raise GovernanceError(
            "live-read governance receipt could not be persisted"
        ) from exc
    return LiveReadGovernance(
        receipt_path=receipt_path,
        evidence_sha256=evidence_sha256,
        cutoff=checked.cutoff,
        exception_label=checked.exception_label,
        account_count=checked.account_count,
        requests=checked.requests,
        max_requests=max_requests,
        review=checked.review,
    )


# --------------------------------------------------------------------------- #
# Transport (governed) and the live CDP transport (never exercised by tests)
# --------------------------------------------------------------------------- #


class Transport(Protocol):
    def get(
        self, path: str, query: Mapping[str, str], provider_account_id: str | None
    ) -> tuple[int, object]: ...

    def post(
        self, path: str, body: Mapping[str, object], provider_account_id: str
    ) -> tuple[int, object]: ...


class GovernedTransport:
    """Reserves every request against the governance gate before delegating."""

    def __init__(self, inner: Transport, governance: LiveReadGovernance) -> None:
        self._inner = inner
        self._governance = governance

    def get(
        self, path: str, query: Mapping[str, str], provider_account_id: str | None
    ) -> tuple[int, object]:
        self._governance.reserve("GET", path)
        return self._inner.get(path, query, provider_account_id)

    def post(
        self, path: str, body: Mapping[str, object], provider_account_id: str
    ) -> tuple[int, object]:
        self._governance.reserve("POST", path)
        return self._inner.post(path, body, provider_account_id)


_ORIGIN = "https://ausgateway.schwab.com"
_POSITIONS_PAGE = "https://client.schwab.com/app/accounts/positions/"


class CdpTransport:  # pragma: no cover - live only, never run by the repository tests
    """Replays the owner's authenticated SPA headers for read-only requests."""

    def __init__(
        self,
        context: Any,
        observed_headers: Mapping[str, str],
        holdings_replay: tuple[Mapping[str, str], str] | None = None,
        page: Any = None,
        holdings_from_page: bool = False,
    ) -> None:
        self._holdings_from_page = holdings_from_page
        self._page = page
        self._context = context
        self._holdings_replay = holdings_replay  # in memory only, never stored
        self._headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Referer": "https://client.schwab.com/",
            **observed_headers,
        }

    def _scoped(self, provider_account_id: str | None) -> dict[str, str]:
        if provider_account_id is None:
            return dict(self._headers)
        return {**self._headers, "Schwab-Client-Ids": provider_account_id}

    @staticmethod
    def _decode(response: Any) -> tuple[int, object]:
        try:
            value = response.json()
        except Exception as exc:
            raise DriverError("Schwab response is not JSON") from exc
        return int(response.status), value

    def get(
        self, path: str, query: Mapping[str, str], provider_account_id: str | None
    ) -> tuple[int, object]:
        response = self._context.request.get(
            _ORIGIN + path,
            headers=self._scoped(provider_account_id),
            params=dict(query),
        )
        return self._decode(response)

    def post(
        self, path: str, body: Mapping[str, object], provider_account_id: str
    ) -> tuple[int, object]:
        if path == HOLDINGS_V2_PATH and self._holdings_from_page and self._page:
            return _read_page_holdings_response(self._page, body)
        if path == HOLDINGS_V2_PATH and self._holdings_replay is not None:
            # exactly the page's own request: its headers (the scoping header as the SPA sends
            # it) and its body text, which equals the approved body (``check_observed_body``)
            headers, text = self._holdings_replay
            if self._page is not None:
                # from inside the page, as its own script would send it (an empty scoping header
                # stays an empty header); the transport has zero retries, a failure raises
                try:
                    reply = self._page.evaluate(
                        _PAGE_POST_SCRIPT,
                        {
                            "url": _ORIGIN + path,
                            "headers": page_fetch_headers(headers),
                            "body": text,
                        },
                    )
                    status = int(reply["status"])
                    try:
                        return status, json.loads(reply["text"])
                    except ValueError as exc:
                        raise DriverError("Schwab response is not JSON") from exc
                except DriverError:
                    raise
                except Exception as exc:  # zero retry: no second request
                    raise DriverError(
                        f"the in-page holdings request failed ({value_free_error(exc)})"
                    ) from exc
            response = self._context.request.post(
                _ORIGIN + path, headers=dict(headers), data=text
            )
            return self._decode(response)
        response = self._context.request.post(
            _ORIGIN + path,
            headers=self._scoped(provider_account_id),
            data=json.dumps(body, separators=(",", ":")),
        )
        return self._decode(response)


_REPLAY_SKIPPED = frozenset(
    {
        "host",
        "content-length",
        "cookie",  # the browser context attaches its own cookies to a context request
        "connection",
        "accept-encoding",
        "user-agent",
    }
)


_PAGE_POST_SCRIPT = (
    "async ({url, headers, body}) => {"
    " const r = await fetch(url, {method: 'POST', headers, body, credentials: 'include'});"
    " return {status: r.status, text: await r.text()}; }"
)
# header names a page script cannot set (the browser sets or refuses them itself)
_FETCH_FORBIDDEN = frozenset(
    {"origin", "referer", "upgrade-insecure-requests", "dnt", "te", "trailer", "via"}
)


def page_fetch_headers(replay: Mapping[str, str]) -> dict[str, str]:
    """``replay`` minus the headers ``fetch`` cannot set from a page (sec-*, origin, referer...)."""

    return {
        name: value
        for name, value in replay.items()
        if name.casefold() not in _FETCH_FORBIDDEN
        and not name.casefold().startswith(("sec-", "proxy-"))
    }


def replay_headers(observed: Mapping[str, str]) -> dict[str, str]:
    """The page's own request headers minus the transport-managed ones (values untouched)."""

    return {
        name: value
        for name, value in observed.items()
        if name.casefold() not in _REPLAY_SKIPPED and not name.startswith(":")
    }


def _canon_json(value: object) -> str:
    """Type-aware equality: ``True`` and ``1`` are different JSON values."""

    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def check_observed_body(post_data: object, approved: Mapping[str, object]) -> str:
    """The page's raw Holdings-V2 body text, accepted only when it equals the approved body.

    Refuses with the key NAMES that differ (never a value)."""

    if not isinstance(post_data, str) or not post_data.strip():
        raise DriverError("the observed HoldingV2 request carried no body")
    try:
        parsed = _object(
            strict_json_loads(post_data.encode("utf-8"), label="holdings body"),
            "holdings body",
        )
    except DriverError:
        raise
    except Exception as exc:
        raise DriverError("the observed HoldingV2 body is not strict JSON") from exc
    if _canon_json(parsed) != _canon_json(dict(approved)):
        only_page = sorted(set(parsed) - set(approved))
        only_evidence = sorted(set(approved) - set(parsed))
        values = sorted(
            k
            for k in set(parsed) & set(approved)
            if _canon_json(parsed[k]) != _canon_json(approved[k])
        )
        raise DriverError(
            "the page's own HoldingV2 body differs from the approved evidence body "
            f"(keys only on the page: {only_page}; only in the evidence: {only_evidence}; "
            f"values differ for: {values}): issue new evidence from `attach-check`"
        )
    return post_data


def dropped_body_keys(post_data: object) -> list[str]:
    """Key names of the page's Holdings-V2 body that the evidence filter drops (names only)."""

    try:
        parsed = strict_json_loads(
            str(post_data).encode("utf-8"), label="holdings body"
        )
    except Exception:
        return []
    if not isinstance(parsed, dict):
        return []
    return sorted(k for k in parsed if k not in _HOLDINGS_BODY_KEYS)


def _observe_holdings_request(
    page: Any, seconds: float = 12
) -> tuple[dict[str, str], str] | None:  # pragma: no cover - live only
    """The page's OWN Holdings-V2 POST (headers and body text), read during a read-only reload."""

    seen: list[tuple[dict[str, str], str]] = []

    def on_request(request: Any) -> None:
        if request.method != "POST" or not request.url.endswith(HOLDINGS_V2_PATH):
            return
        try:
            headers = dict(request.all_headers())
        except Exception:
            headers = dict(request.headers)
        seen.append((headers, request.post_data or ""))

    page.on("request", on_request)
    try:
        page.reload(wait_until="domcontentloaded")
        waited = 0.0
        while not seen and waited < seconds:
            page.wait_for_timeout(500)
            waited += 0.5
    finally:
        page.remove_listener("request", on_request)
    return seen[0] if seen else None


def value_free_error(exc: BaseException) -> str:
    """Exception class and message, digit runs of 4+ masked, first 160 characters."""

    text = re.sub(r"\d{4,}", "#", str(exc)).replace("\n", " ")
    return f"{type(exc).__name__}: {text}"[:160]


_ORIGIN_PAGES = "https://client.schwab.com/"


def _read_page_holdings_response(
    page: Any, approved: Mapping[str, object]
) -> tuple[int, object]:  # pragma: no cover
    """Let the SPA send its OWN Holdings-V2 request (a reload of the page) and read the response:
    nothing of ours is replayed. One request (the governed reservation already counted it)."""

    try:  # settle first: a page still navigating destroys the execution context
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    if not str(page.url).startswith(_ORIGIN_PAGES):
        raise DriverError("the page left client.schwab.com before the holdings read")
    seen: list[Any] = []

    def on_response(response: Any) -> None:
        request = response.request
        if request.method == "POST" and request.url.endswith(HOLDINGS_V2_PATH):
            seen.append(response)

    page.on("response", on_response)
    try:
        page.reload(wait_until="domcontentloaded")
        waited = 0.0
        while not seen and waited < 30:
            page.wait_for_timeout(500)
            waited += 0.5
    except Exception as exc:
        raise DriverError(f"holdings read failed ({value_free_error(exc)})") from exc
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass
    if not seen:
        raise DriverError(
            "the page did not send its own HoldingV2 request in 30 seconds"
        )
    response = seen[0]
    # the body of the request the page actually sent must equal the approved body, else the
    # response is discarded unread (the reservation is already made: fail closed)
    check_observed_body(response.request.post_data, approved)
    try:
        return int(response.status), response.json()
    except Exception as exc:
        raise DriverError(
            f"the page's own HoldingV2 response is not JSON ({value_free_error(exc)})"
        ) from exc


def _observe_headers(page: Any) -> dict[str, str]:  # pragma: no cover - live only
    def is_api(request: Any) -> bool:
        return (
            request.method == "GET"
            and request.url.startswith(_ORIGIN + "/")
            and "/api/" in request.url
        )

    with page.expect_request(is_api) as pending:
        if page.url.startswith("https://client.schwab.com/"):
            page.reload(wait_until="domcontentloaded")
        else:
            page.goto(_POSITIONS_PAGE, wait_until="domcontentloaded")
    observed = {key.casefold(): value for key, value in pending.value.headers.items()}
    chosen = {
        name: observed[name] for name in _OBSERVED_HEADER_NAMES if observed.get(name)
    }
    if "authorization" not in chosen:
        raise DriverError("authenticated Schwab SPA request was not observed")
    canonical_case = {
        "authorization": "Authorization",
        "correlatorid": "CorrelatorID",
        "schwab-channelcode": "Schwab-ChannelCode",
        "schwab-client-appid": "Schwab-Client-AppId",
        "schwab-client-channel": "Schwab-Client-Channel",
        "schwab-client-correlid": "Schwab-Client-CorrelId",
        "schwab-clientapp-name": "Schwab-ClientApp-Name",
        "schwab-env": "Schwab-Env",
        "schwab-environment": "Schwab-Environment",
        "schwab-resource-version": "Schwab-Resource-Version",
    }
    return {canonical_case[name]: value for name, value in chosen.items()}


# --------------------------------------------------------------------------- #
# Raw staging, run, manifest
# --------------------------------------------------------------------------- #


def _write_new(
    root: Path, relative: str, payload: bytes, role: str
) -> dict[str, object]:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as handle:
            handle.write(payload)
    except FileExistsError as exc:
        raise DriverError("staged artifact already exists") from exc
    return {
        "path": relative,
        "role": role,
        "sha256": _sha256(payload),
        "size_bytes": len(payload),
    }


def _error_hint(raw: object) -> str:
    """Key names of a failed response only (identifier-shaped, bounded): the provider's message
    text can carry names, symbols and amounts and is never emitted."""

    if not isinstance(raw, dict):
        return ""
    keys = sorted(
        k for k in raw if isinstance(k, str) and re.fullmatch(r"[A-Za-z_]{1,32}", k)
    )
    return f" (response keys {keys[:8]})"


def _single_ok(status: int, name: str, raw: object = None) -> None:
    if status != 200:
        raise DriverError(
            f"{name} request failed with status {status}{_error_hint(raw)}"
        )


def run_capture(
    *,
    transport: Transport,
    governance: LiveReadGovernance,
    crosswalk: Mapping[str, str],
    targets: Sequence[TargetLike],
    cutoff: Cutoff,
    staging_root: Path,
    run_id: str,
    clock: Callable[[], datetime] | None = None,
    live_exercised: bool = False,
) -> dict[str, object]:
    """Capture holdings, balances and transactions under one governed run."""

    now = clock or (lambda: datetime.now(timezone.utc))
    if _RUN_ID.fullmatch(run_id) is None:
        raise DriverError("run id is invalid")
    if governance.cutoff != cutoff:
        raise GovernanceError("requested cutoff differs from the approved cutoff")
    if governance.account_count != len(crosswalk):
        raise GovernanceError("crosswalk size differs from the approved account count")
    if {t.provider_account_id: t.internal_account_id for t in targets} != dict(
        crosswalk
    ):
        raise DriverError("retained transaction targets differ from the crosswalk")
    label = governance.exception_label
    run_dir = staging_root / run_id
    if run_dir.exists():
        raise DriverError("run directory already exists")
    run_dir.mkdir(parents=True)
    started = now()
    governed = GovernedTransport(transport, governance)
    artifacts: list[dict[str, object]] = []
    requests: list[dict[str, object]] = []

    holdings_req = governance.request_for("holdings.v2")
    # The book may be read at any moment between request and response, so the
    # request start must already be inside the allowed window (not only the end).
    assess_timing(now(), cutoff, exception_label=label)
    # Empty Schwab-Client-Ids reads every account (the SPA's "all accounts" call).
    status, holdings_raw = governed.post(
        holdings_req.path, dict(holdings_req.body or {}), ""
    )
    holdings_at = now()
    _single_ok(status, "holdings", holdings_raw)
    artifacts.append(
        _write_new(run_dir, "raw/holdings.v2.json", _canonical(holdings_raw), "RAW")
    )
    requests.append({"capability": "holdings.v2", "status": status})

    balances_req = governance.request_for("balances.historical")
    balances_raw: dict[str, object] = {}
    for external, internal in sorted(crosswalk.items(), key=lambda item: item[1]):
        status, value = governed.get(balances_req.path, balances_req.query, external)
        _single_ok(status, "balances")
        balances_raw[internal] = value
        artifacts.append(
            _write_new(
                run_dir,
                f"raw/balances.historical/{internal}.json",
                _canonical(value),
                "RAW",
            )
        )
        requests.append(
            {
                "account_id": internal,
                "capability": "balances.historical",
                "status": status,
            }
        )
    balances_at = now()

    positions = normalize_holdings(
        holdings_raw,
        crosswalk=crosswalk,
        cutoff=cutoff,
        captured_at=holdings_at,
        exception_label=label,
    )
    timing = assess_timing(balances_at, cutoff, exception_label=label)
    balances = normalize_balances(
        balances_raw, cutoff=cutoff, timing=timing, exception_label=label
    )
    artifacts.append(
        _write_new(
            run_dir, "normalized/positions.json", _canonical(positions), "NORMALIZED"
        )
    )
    artifacts.append(
        _write_new(
            run_dir, "normalized/balances.json", _canonical(balances), "NORMALIZED"
        )
    )

    transactions_req = governance.request_for("transactions.history")

    def request_page(
        provider_account_id: str, body: dict[str, object]
    ) -> tuple[int, object]:
        return governed.post(transactions_req.path, body, provider_account_id)

    transactions_manifest = _TRANSACTION_CAPTURE.capture_transaction_history(
        request_page=request_page,
        targets=targets,
        output_root=run_dir / "transactions",
    )
    tx_summary = _bind_transactions(run_dir, transactions_manifest, cutoff, artifacts)
    requests.append(
        {"capability": "transactions.history", "page_requests": tx_summary["pages"]}
    )
    finished = now()

    manifest: dict[str, object] = {
        "accounts": sorted(set(crosswalk.values())),
        "artifacts": sorted(artifacts, key=lambda item: str(item["path"])),
        "catalog_sha256": catalog_sha256(),
        "cutoff": cutoff.to_dict(),
        "driver_version": DRIVER_VERSION,
        "evidence_sha256": governance.evidence_sha256,
        "exception_label": label,
        "finished_at_utc": finished.astimezone(timezone.utc).isoformat(),
        "live_exercised": live_exercised,
        "normalizer_version": NORMALIZER_VERSION,
        "provider": "SCHWAB",
        "request_count": governance.used_requests,
        "requests": requests,
        "run_id": run_id,
        "schema_version": SCHEMA_VERSION,
        "started_at_utc": started.astimezone(timezone.utc).isoformat(),
        "terms_sha256": TERMS_SHA256,
        "transactions": tx_summary["accounts"],
        "unverified_shapes": list(UNVERIFIED_SHAPES),
    }
    _write_new(run_dir, "manifest.json", _canonical(manifest), "MANIFEST")
    return manifest


def _txn_date(value: object) -> date:
    # Schwab posts as-of rows as "MM/DD/YYYY as of MM/DD/YYYY": the posting date is the first
    # date (the rule of tools/schwab_rollback.py); the raw text, with its as-of date, stays in
    # the retained row.
    first = _text(value, "transaction date").split(" as of ", 1)[0]
    return _provider_date(first, "transaction date")


def _bind_transactions(
    run_dir: Path,
    child: Mapping[str, object],
    cutoff: Cutoff,
    artifacts: list[dict[str, object]],
) -> dict[str, Any]:
    """Hash-bind the existing transaction capture's files into this manifest."""

    child_accounts = _object(child.get("accounts"), "transaction accounts")
    summary: dict[str, dict[str, object]] = {}
    pages = 0
    for internal in sorted(child_accounts):
        state = _object(child_accounts[internal], "transaction account state")
        if state.get("terminal") is not True:
            raise DriverError("transaction history is not terminal")
        pages += int(state["page_count"])
        normalized = (
            run_dir
            / "transactions"
            / "normalized"
            / "wch"
            / "transactions"
            / f"{internal}.json"
        )
        rows = strict_json_loads(normalized.read_bytes(), label="transactions")
        if not isinstance(rows, list):
            raise DriverError("transactions must be a list")
        dates = [
            _txn_date(_object(row, "transaction").get("transactionDate"))
            for row in rows
        ]
        summary[internal] = {
            "after_cutoff_count": sum(day > cutoff.as_of_date for day in dates),
            "count": len(rows),
            "latest_date": max(dates).isoformat() if dates else None,
            "terminal": True,
        }
    for entry in _objects(child.get("artifacts"), "transaction artifacts"):
        artifacts.append(
            {
                "path": "transactions/" + str(entry["path"]),
                "role": "TRANSACTIONS",
                "sha256": entry["sha256"],
                "size_bytes": entry["size_bytes"],
            }
        )
    manifest_bytes = (run_dir / "transactions" / "manifest.json").read_bytes()
    artifacts.append(
        {
            "path": "transactions/manifest.json",
            "role": "TRANSACTIONS",
            "sha256": _sha256(manifest_bytes),
            "size_bytes": len(manifest_bytes),
        }
    )
    return {"accounts": summary, "pages": pages}


# --------------------------------------------------------------------------- #
# Independent verifier
# --------------------------------------------------------------------------- #


def _load(path: Path, label: str) -> dict[str, Any]:
    try:
        return _object(strict_json_loads(path.read_bytes(), label=label), label)
    except (OSError, DriverError) as exc:
        raise DriverError(f"{label} is unreadable or invalid") from exc
    except Exception as exc:
        raise DriverError(f"{label} is not strict JSON") from exc


# Public names for sibling tools (the architecture check forbids importing another
# module's private helpers).
canonical_bytes = _canonical
json_object = _object
json_objects = _objects
text_value = _text
decimal_value = _decimal_or_none
aware_utc = _aware_utc
load_json_file = _load


def _check_as_of(
    row: Mapping[str, Any],
    cutoff: date,
    label: object,
    name: str,
    *,
    late: bool = False,
) -> None:
    offset = (date.fromisoformat(str(row["as_of_date"])) - cutoff).days
    if row.get("as_of_offset_days") != offset:
        raise DriverError(f"{name} offset is inconsistent")
    if offset != 0 and (
        row.get("as_of_exception_label") != label or (label is None and not late)
    ):
        raise DriverError(f"{name} differs from the cutoff without its label")
    if offset == 0 and row.get("as_of_exception_label") is not None:
        raise DriverError(f"{name} carries a label without an offset")


def verify_run(
    run_dir: Path, *, crosswalk: Mapping[str, str] | None = None
) -> dict[str, object]:
    """Re-check a staged run from its bytes; raises DriverError on any failure."""

    try:
        return _verify_run(run_dir, crosswalk)
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        if isinstance(exc, DriverError):
            raise
        raise DriverError("run contents are malformed") from exc


def _verify_run(
    run_dir: Path, crosswalk: Mapping[str, str] | None
) -> dict[str, object]:

    manifest = _load(run_dir / "manifest.json", "manifest")
    _strict_keys_driver(
        manifest,
        {
            "accounts", "artifacts", "catalog_sha256", "cutoff", "driver_version",
            "evidence_sha256", "exception_label", "finished_at_utc", "live_exercised",
            "normalizer_version", "provider", "request_count", "requests", "run_id",
            "schema_version", "started_at_utc", "terms_sha256", "transactions",
            "unverified_shapes",
        },
    )  # fmt: skip
    if manifest["provider"] != "SCHWAB" or manifest["schema_version"] != SCHEMA_VERSION:
        raise DriverError("manifest identity is unsupported")
    if manifest["catalog_sha256"] != catalog_sha256():
        raise DriverError("manifest catalog differs from this driver")
    cutoff = parse_cutoff(_object(manifest["cutoff"], "cutoff").get("as_of_date"))
    label = _label(manifest["exception_label"])
    listed = _objects(manifest["artifacts"], "artifacts")
    expected_files = {"manifest.json"}
    for entry in listed:
        relative = _text(entry.get("path"), "artifact path")
        if relative.startswith(("/", "..")) or ".." in relative.split("/"):
            raise DriverError("artifact path is unsafe")
        path = run_dir / relative
        if not path.is_file() or path.is_symlink():
            raise DriverError("artifact is missing")
        payload = path.read_bytes()
        if _sha256(payload) != entry.get("sha256") or len(payload) != entry.get(
            "size_bytes"
        ):
            raise DriverError("artifact bytes differ from the manifest")
        expected_files.add(relative)
    present = {
        p.relative_to(run_dir).as_posix() for p in run_dir.rglob("*") if p.is_file()
    }
    if present != expected_files:
        raise DriverError("run directory holds files the manifest does not bind")

    accounts = manifest["accounts"]
    positions = _load(run_dir / "normalized/positions.json", "positions")
    balances = _load(run_dir / "normalized/balances.json", "balances")
    if (
        positions.get("accounts") != accounts
        or positions.get("exception_label") != label
    ):
        raise DriverError("positions scope or label differs from the manifest")
    held = _objects(positions.get("positions"), "positions")
    if not held:
        raise DriverError("positions are empty")
    for row in held + _objects(positions.get("sweep_vehicles"), "sweep vehicles"):
        if row.get("account_id") not in accounts:
            raise DriverError("position account is outside the manifest scope")
        quantity = _decimal_or_none(row.get("quantity"))
        market_value = _decimal_or_none(row.get("market_value_usd"))
        if quantity is None or quantity == 0 or market_value is None:
            raise DriverError("held position lacks a quantity or market value")
        _check_as_of(
            row,
            cutoff.as_of_date,
            label,
            "position",
            late=_object(positions.get("capture"), "capture").get("capture_mode")
            == MODE_LATE,
        )
    capture = _object(positions.get("capture"), "capture")
    captured = _aware_utc(capture.get("captured_at_utc"), "captured_at_utc")
    if assess_timing(captured, cutoff, exception_label=label).to_dict() != capture:
        raise DriverError("positions capture block differs from its capture time")
    brows = _objects(balances.get("balances"), "balances")
    if sorted(str(row["account_id"]) for row in brows) != accounts:
        raise DriverError("balance accounts differ from the manifest scope")
    if balances.get("exception_label") != label:
        raise DriverError("balances label differs from the manifest")
    balances_captured = _aware_utc(
        _object(balances.get("capture"), "balances capture").get("captured_at_utc"),
        "balances captured_at_utc",
    )
    if (
        assess_timing(balances_captured, cutoff, exception_label=label).to_dict()
        != balances["capture"]
    ):
        raise DriverError("balances capture block differs from its capture time")
    cash = _objects(positions.get("cash_balances"), "cash balances")
    if sorted(str(row["account_id"]) for row in cash) != sorted(
        {str(row["account_id"]) for row in cash}
    ) or not {str(row["account_id"]) for row in cash} <= set(accounts):
        raise DriverError("cash balance scope differs from the manifest")
    if any(_decimal_or_none(row.get("cash_investments_usd")) is None for row in cash):
        raise DriverError("cash balance value is null")
    for brow in brows:
        if _decimal_or_none(brow.get("account_value_usd")) is None:
            raise DriverError("balance value is null")
        _check_as_of(
            brow,
            cutoff.as_of_date,
            label,
            "balance",
            late=_object(balances.get("capture"), "capture").get("capture_mode")
            == MODE_LATE,
        )
    transactions = _object(manifest["transactions"], "transactions")
    if sorted(transactions) != accounts or not all(
        _object(v, "transaction summary").get("terminal") is True
        for v in transactions.values()
    ):
        raise DriverError("transaction history is not terminal for every account")
    for internal, summary in transactions.items():
        _verify_transaction_pages(
            run_dir, internal, _object(summary, "transaction summary")
        )
    if crosswalk is not None:
        blob = b"".join(
            (run_dir / name).read_bytes()
            for name in sorted(expected_files)
            if not name.startswith("raw/")
        )
        if any(external.encode("utf-8") in blob for external in crosswalk):
            raise DriverError("a provider account id appears in non-raw output")
        raw = strict_json_loads(
            (run_dir / "raw/holdings.v2.json").read_bytes(), label="raw"
        )
        again = normalize_holdings(
            raw,
            crosswalk=crosswalk,
            cutoff=cutoff,
            captured_at=captured,
            exception_label=label,
        )
        if _canonical(again) != _canonical(positions):
            raise DriverError("positions do not reproduce from the raw response")
        raw_balances = {
            internal: strict_json_loads(
                (run_dir / f"raw/balances.historical/{internal}.json").read_bytes(),
                label="raw balances",
            )
            for internal in accounts
        }
        again_balances = normalize_balances(
            raw_balances,
            cutoff=cutoff,
            timing=assess_timing(balances_captured, cutoff, exception_label=label),
            exception_label=label,
        )
        if _canonical(again_balances) != _canonical(balances):
            raise DriverError("balances do not reproduce from the raw responses")
    return {
        "account_count": len(accounts),
        "artifact_count": len(listed),
        "position_count": len(held),
        "status": "VERIFIED",
    }


def _verify_transaction_pages(
    run_dir: Path, internal: str, summary: Mapping[str, Any]
) -> None:
    """Recompute terminality and counts from the staged pages themselves."""

    base = run_dir / "transactions"
    child = _load(base / "manifest.json", "transaction manifest")
    state = _object(_object(child.get("accounts"), "accounts").get(internal), "state")
    page_dir = base / "pages" / internal
    names = sorted(p.name for p in page_dir.glob("*.json") if ".request." not in p.name)
    if not names or names != [f"{n:04d}.json" for n in range(len(names))]:
        raise DriverError("transaction pages are not contiguous")
    rows = 0
    for position, name in enumerate(names):
        page = _load(page_dir / name, "transaction page")
        if "bookmark" not in page:
            raise DriverError("transaction page omits its bookmark")
        last = position == len(names) - 1
        if (page["bookmark"] is None) != last:
            raise DriverError("transaction history is not terminal at its last page")
        rows += len(_objects(page.get("brokerageTransactions"), "page rows"))
    normalized = strict_json_loads(
        (
            base / "normalized" / "wch" / "transactions" / f"{internal}.json"
        ).read_bytes(),
        label="transactions",
    )
    if not isinstance(normalized, list):
        raise DriverError("transactions must be a list")
    counts = {
        rows,
        len(normalized),
        summary.get("count"),
        state.get("transaction_count"),
    }
    if len(counts) != 1 or state.get("page_count") != len(names):
        raise DriverError("transaction page and row counts do not reconcile")


def _strict_keys_driver(value: dict[str, Any], keys: set[str]) -> None:
    if set(value) != keys:
        raise DriverError("manifest has an invalid field set")


# --------------------------------------------------------------------------- #
# Live entry and CLI
# --------------------------------------------------------------------------- #


def capture_live(
    *,
    evidence: Path | None,
    receipt_root: Path,
    cdp_url: str,
    crosswalk_path: Path,
    selected_source_root: Path,
    staging_root: Path,
    run_id: str,
    cutoff: Cutoff,
    exception_label: str | None = None,
) -> dict[str, object]:  # pragma: no cover - live only
    """One live capture; never called by the repository tests.

    Without evidence the approved holdings body is the page's own request body.
    """

    checked = None if evidence is None else validate_evidence(evidence)
    crosswalk = parse_crosswalk(_load(crosswalk_path, "crosswalk"))
    targets = _TRANSACTION_CAPTURE.load_retained_targets(selected_source_root)
    try:
        sync_playwright = importlib.import_module("playwright.sync_api").sync_playwright
    except ImportError as exc:
        raise DriverError("Playwright is required for live Schwab capture") from exc
    replay_mode = os.environ.get("QE_SCHWAB_HOLDINGS_REPLAY") == "1"
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(cdp_url)
        if not browser.contexts:
            raise DriverError("attached browser has no default context")
        context = browser.contexts[0]
        pages = [
            p for p in context.pages if p.url.startswith("https://client.schwab.com/")
        ]
        if not pages:
            raise DriverError("open an authenticated Schwab page before capture")
        if checked is None:
            _headers, post_data, _accounts = _observe_with_body(pages[0], 20.0)
            if post_data is None:
                raise DriverError(
                    "no HoldingV2 request was observed: open the Schwab "
                    "holdings/positions page and run capture again"
                )
            checked = capture_limits(
                cutoff=cutoff,
                account_count=len(crosswalk),
                holdings_body=extract_holdings_body(post_data),
                run_id=run_id,
                exception_label=exception_label,
            )
        approved = next(
            (r.body for r in checked.requests if r.capability == "holdings.v2"), None
        )
        # the receipt counts every request, so it is opened before the first governed read
        governance = open_receipt(checked, receipt_root)
        observed_headers = _observe_headers(pages[0])
        replay = None
        if replay_mode:
            page_request = _observe_holdings_request(pages[0])
            if page_request is None:
                raise DriverError("the page's own HoldingV2 request was not observed")
            text = check_observed_body(page_request[1], approved or {})
            replay = (replay_headers(page_request[0]), text)
        transport = CdpTransport(
            context,
            observed_headers,
            replay,
            pages[0],
            # primary: the SPA sends its own request, its body is checked against the approved
            # body and the response is read; the in-page replay is an explicit alternative
            holdings_from_page=not replay_mode,
        )
        return run_capture(
            transport=transport,
            governance=governance,
            crosswalk=crosswalk,
            targets=targets,
            cutoff=cutoff,
            staging_root=staging_root,
            run_id=run_id,
            live_exercised=True,
        )


def build_evidence(
    *,
    cutoff: Cutoff,
    account_count: int,
    holdings_body: Mapping[str, object],
    review_identity: str,
    review_reference: str,
    issued_at: datetime,
    expires_at: datetime,
    max_requests: int,
    exception_label: str | None = None,
) -> dict[str, object]:
    """The evidence document for one capture; the driver fills every hash."""

    return {
        "authority": {
            "expires_at": expires_at.astimezone(timezone.utc).isoformat(),
            "issued_at": issued_at.astimezone(timezone.utc).isoformat(),
            "status": "CURRENT",
        },
        "catalog": {"sha256": catalog_sha256()},
        "cutoff": {
            "as_of_date": cutoff.as_of_date.isoformat(),
            "close_time_zone": CLOSE_TIME_ZONE,
        },
        "exception_label": exception_label,
        "metering": {"max_requests": max_requests, "retry_count": 0},
        "operation": "capture",
        "review": {"identity": review_identity, "reference": review_reference},
        "schema_version": SCHEMA_VERSION,
        "scope": {
            "account_count": account_count,
            "requests": _catalog_requests(holdings_body),
        },
        "terms": {"sha256": TERMS_SHA256, "version": TERMS_VERSION},
    }


def _require_workable_budget(checked: ValidatedEvidence) -> None:
    """A capture makes one holdings request, one balance request per account and at least one
    transaction page per account; a smaller budget would consume the evidence and fail."""

    needed = 1 + 2 * checked.account_count
    if checked.max_requests < needed:
        raise GovernanceError(
            f"max_requests {checked.max_requests} cannot complete a capture of "
            f"{checked.account_count} accounts (at least {needed})"
        )


def _evidence_summary(checked: ValidatedEvidence) -> dict[str, object]:
    return {
        "account_count": checked.account_count,
        "as_of_date": checked.cutoff.as_of_date.isoformat(),
        "catalog_sha256": catalog_sha256(),
        "evidence_sha256": checked.evidence_sha256,
        "expires_at": checked.expires_at.isoformat(),
        "issued_at": checked.issued_at.isoformat(),
        "max_requests": checked.max_requests,
        "review": checked.review,
        "terms_sha256": TERMS_SHA256,
    }


def _make_evidence(args: argparse.Namespace) -> dict[str, object]:
    body = strict_json_loads(args.holdings_body.read_bytes(), label="holdings body")
    issued = _aware_utc(args.issued_at, "issued_at")
    document = build_evidence(
        cutoff=parse_cutoff(args.cutoff),
        account_count=args.account_count,
        holdings_body=_object(body, "holdings body"),
        review_identity=args.review_identity,
        review_reference=args.review_reference,
        issued_at=issued,
        expires_at=_aware_utc(args.expires_at, "expires_at"),
        max_requests=args.max_requests,
        exception_label=args.exception_label,
    )
    payload = json.dumps(document, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    try:
        with args.output.open("xb") as handle:  # create-only, like the raw staging
            handle.write(payload)
    except FileExistsError as exc:
        raise DriverError("output already exists") from exc
    try:
        # Same checks authorize runs, evaluated at issue time; none consumed.
        checked = validate_evidence(args.output, now=lambda: issued)
        _require_workable_budget(checked)
    except DriverError:
        args.output.unlink(missing_ok=True)
        raise
    return _evidence_summary(checked)


def _check_evidence(args: argparse.Namespace) -> dict[str, object]:
    checked = validate_evidence(args.evidence)
    _require_workable_budget(checked)
    summary = _evidence_summary(checked)
    if args.receipt_root is not None:
        summary["already_consumed"] = (
            args.receipt_root / f"{checked.evidence_sha256}.json"
        ).exists()
    return summary


def build_crosswalk(source_root: Path, output: Path) -> dict[str, object]:
    """Write the restricted crosswalk the retained terminal targets define.

    Create-only; the provider ids go to the file and never to stdout. The result
    is exactly what ``run_capture`` compares against the targets, so a capture
    cannot start from a crosswalk that disagrees with them.
    """

    try:
        targets = _TRANSACTION_CAPTURE.load_retained_targets(source_root)
    except (SchwabCaptureError, OSError, ValueError) as exc:
        raise DriverError("retained targets could not be loaded") from exc
    rows = sorted(
        (
            {
                "external_account_id": t.provider_account_id,
                "internal_account_id": t.internal_account_id,
            }
            for t in targets
        ),
        key=lambda row: row["internal_account_id"],
    )
    payload = json.dumps({"crosswalk": rows}, indent=2, sort_keys=True).encode()
    parse_crosswalk(json.loads(payload))  # exact, one-to-one, no redaction
    try:
        with output.open("xb") as handle:
            handle.write(payload + b"\n")
    except FileExistsError as exc:
        raise DriverError("output already exists") from exc
    return {"account_count": len(rows), "output_sha256": _sha256(payload + b"\n")}


def extract_holdings_body(post_data: object) -> dict[str, object]:
    """The page's own HoldingV2 body, reduced to the keys the gate allows."""

    if not isinstance(post_data, str) or not post_data.strip():
        raise DriverError("the observed HoldingV2 request carried no body")
    try:
        parsed = strict_json_loads(post_data.encode("utf-8"), label="holdings body")
    except Exception as exc:
        raise DriverError("the observed HoldingV2 body is not strict JSON") from exc
    kept = {k: v for k, v in _object(parsed, "holdings body").items()
            if k in _HOLDINGS_BODY_KEYS}  # fmt: skip
    return _parse_body("holdings.v2", kept) or {}


def attach_check(
    *,
    cdp_url: str,
    connect: Callable[[str], Any],
    observe: Callable[[Any], tuple[dict[str, str], str | None, list[str] | None]],
    capture_body_out: Path | None = None,
    crosswalk: Mapping[str, str] | None = None,
) -> dict[str, object]:
    """Attach and observe the page's own requests; no governed request, no evidence.

    ``observe`` reloads the Schwab page, reads one of the SPA's own API requests
    (as ``capture`` does first) and, passively, the body of its own HoldingV2
    POST. Header values are never returned or stored; only their names.
    """

    browser = connect(cdp_url)
    if not browser.contexts:
        raise DriverError("attached browser has no default context")
    pages = [
        page
        for page in browser.contexts[0].pages
        if page.url.startswith("https://client.schwab.com/")
    ]
    if len(pages) != 1:
        raise DriverError(
            f"expected exactly one client.schwab.com page, found {len(pages)}"
        )
    headers, post_data, page_accounts = observe(pages[0])
    result: dict[str, object] = {
        "authenticated_request_observed": "Authorization" in headers,
        "governed_requests": 0,
        "observed_header_names": sorted(headers),
        "ok": "Authorization" in headers,
        "schwab_pages": len(pages),
    }
    if capture_body_out is not None:
        if post_data is None:
            raise DriverError(
                "no HoldingV2 request was observed in the wait window: open the "
                "Schwab holdings/positions page (read-only navigation) and run "
                "attach-check again, or STOP and use the retained UI method"
            )
        payload = _canonical(extract_holdings_body(post_data))
        try:
            with capture_body_out.open("xb") as handle:
                handle.write(payload)
        except FileExistsError as exc:
            raise DriverError("output already exists") from exc
        result["holdings_body_sha256"] = _sha256(payload)
        result["holdings_body_keys"] = sorted(json.loads(payload))
        # a page body with keys outside the allowed set cannot be replayed by capture
        result["holdings_body_dropped_keys"] = dropped_body_keys(post_data)
    if crosswalk is not None:
        result.update(_compare_accounts(page_accounts, crosswalk))
    return result


def _compare_accounts(
    page_accounts: list[str] | None, crosswalk: Mapping[str, str]
) -> dict[str, object]:
    """The page's account set against the crosswalk; ids and values never shown."""

    if page_accounts is None:
        raise DriverError(
            "no HoldingV2 response was observed in the wait window: open the "
            "Schwab holdings/positions page (read-only navigation) and run "
            "attach-check again, or STOP and use the retained UI method"
        )
    page = set(page_accounts)
    if len(page) != len(page_accounts):
        raise DriverError("the page lists an account twice")
    missing = sorted(crosswalk[x] for x in set(crosswalk) - page)
    extra = sorted(_sha256(x.encode("utf-8"))[:8] for x in page - set(crosswalk))
    report: dict[str, object] = {
        "accounts_on_page": len(page),
        "accounts_in_crosswalk": len(crosswalk),
        "crosswalk_accounts_missing_on_page": missing,
        "page_accounts_not_in_crosswalk_hash8": extra,
    }
    if missing or extra:
        raise DriverError(
            "the page's account set differs from the crosswalk: "
            + json.dumps(report, sort_keys=True)
        )
    report["account_set_matches"] = True
    return report


def _observe_with_body(
    page: Any, seconds: float
) -> tuple[
    dict[str, str], str | None, list[str] | None
]:  # pragma: no cover - live only
    seen: list[Any] = []

    def on_response(response: Any) -> None:
        request = response.request
        if request.method == "POST" and request.url.endswith(HOLDINGS_V2_PATH):
            seen.append(response)

    page.on("response", on_response)
    try:
        headers = _observe_headers(page)
        waited = 0.0
        while not seen and waited < seconds:
            page.wait_for_timeout(500)
            waited += 0.5
    finally:
        page.remove_listener("response", on_response)
    if not seen:
        return headers, None, None
    response = seen[0]
    accounts: list[str] | None = None
    try:  # only the account ids leave this function; values are dropped here
        document = response.json()
        rows = document.get("accounts") if isinstance(document, dict) else None
        if isinstance(rows, list):
            accounts = [str(r.get("accountId")) for r in rows if isinstance(r, dict)]
    except Exception:
        accounts = None
    return headers, response.request.post_data, accounts


def _attach_live(args: argparse.Namespace) -> dict[str, object]:  # pragma: no cover
    try:
        sync_playwright = importlib.import_module("playwright.sync_api").sync_playwright
    except ImportError as exc:
        raise DriverError("Playwright is required for live Schwab capture") from exc
    with sync_playwright() as playwright:
        return attach_check(
            cdp_url=args.cdp_url,
            connect=playwright.chromium.connect_over_cdp,
            observe=lambda page: _observe_with_body(page, args.wait_seconds),
            capture_body_out=args.capture_body_out,
            crosswalk=(
                parse_crosswalk(_load(args.crosswalk, "crosswalk"))
                if args.crosswalk
                else None
            ),
        )


def _normalize_offline(args: argparse.Namespace) -> dict[str, object]:
    crosswalk = parse_crosswalk(_load(args.crosswalk, "crosswalk"))
    raw = strict_json_loads(args.raw_response.read_bytes(), label="raw holdings")
    document = normalize_holdings(
        raw,
        crosswalk=crosswalk,
        cutoff=parse_cutoff(args.cutoff),
        captured_at=_aware_utc(args.captured_at, "captured_at"),
        exception_label=args.exception_label,
    )
    payload = _canonical(document)
    try:
        with args.output.open("xb") as handle:
            handle.write(payload)
    except FileExistsError as exc:
        raise DriverError("output already exists") from exc
    return {"position_count": len(_objects(document["positions"], "positions")),
            "sha256": _sha256(payload)}  # fmt: skip


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("catalog", help="print the approved-read catalog identity")
    capture = sub.add_parser("capture", help="live read (no approval needed)")
    capture.add_argument("--evidence", type=Path, help="optional evidence file")
    capture.add_argument(
        "--exception-label",
        help="reason a capture may be taken outside the normal timing window",
    )
    capture.add_argument("--receipt-root", required=True, type=Path)
    capture.add_argument("--cdp-url", required=True)
    capture.add_argument("--crosswalk", required=True, type=Path)
    capture.add_argument("--selected-source-root", required=True, type=Path)
    capture.add_argument("--staging-root", required=True, type=Path)
    capture.add_argument("--run-id", required=True)
    capture.add_argument("--cutoff", required=True)
    normalize = sub.add_parser(
        "normalize-holdings", help="offline: normalize one retained holdings response"
    )
    normalize.add_argument("raw_response", type=Path)
    normalize.add_argument("crosswalk", type=Path)
    normalize.add_argument("output", type=Path)
    normalize.add_argument("--cutoff", required=True)
    normalize.add_argument("--captured-at", required=True)
    normalize.add_argument("--exception-label")
    make = sub.add_parser(
        "make-evidence",
        help="offline: write create-only governance evidence and validate it",
    )
    make.add_argument("--output", required=True, type=Path)
    make.add_argument("--cutoff", required=True)
    make.add_argument("--account-count", required=True, type=int)
    make.add_argument("--holdings-body", required=True, type=Path)
    make.add_argument("--review-identity", required=True)
    make.add_argument("--review-reference", required=True)
    make.add_argument("--issued-at", required=True)
    make.add_argument("--expires-at", required=True)
    make.add_argument("--max-requests", required=True, type=int)
    make.add_argument("--exception-label")
    check = sub.add_parser(
        "check-evidence",
        help="offline: run the authorization checks without consuming the evidence",
    )
    check.add_argument("evidence", type=Path)
    check.add_argument("--receipt-root", type=Path)
    crosswalk = sub.add_parser(
        "build-crosswalk",
        help="offline: write the restricted crosswalk from the retained targets",
    )
    crosswalk.add_argument("--selected-source-root", required=True, type=Path)
    crosswalk.add_argument("--out", required=True, type=Path)
    attach = sub.add_parser(
        "attach-check",
        help="live, no evidence: attach over CDP and observe the page's headers",
    )
    attach.add_argument("--cdp-url", required=True)
    attach.add_argument("--capture-body-out", type=Path)
    attach.add_argument("--crosswalk", type=Path)
    attach.add_argument("--wait-seconds", type=float, default=20.0)
    verify = sub.add_parser("verify", help="re-check a staged run from its bytes")
    verify.add_argument("run_dir", type=Path)
    verify.add_argument("--crosswalk", type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.command == "catalog":
            result: dict[str, object] = {
                "catalog_sha256": catalog_sha256(),
                "entries": [entry.row() for entry in catalog()],
                "terms_sha256": TERMS_SHA256,
            }
        elif args.command == "capture":  # pragma: no cover - live only
            result = capture_live(
                evidence=args.evidence,
                receipt_root=args.receipt_root,
                cdp_url=args.cdp_url,
                crosswalk_path=args.crosswalk,
                selected_source_root=args.selected_source_root,
                staging_root=args.staging_root,
                run_id=args.run_id,
                cutoff=parse_cutoff(args.cutoff),
                exception_label=args.exception_label,
            )
        elif args.command == "normalize-holdings":
            result = _normalize_offline(args)
        elif args.command == "make-evidence":
            result = _make_evidence(args)
        elif args.command == "check-evidence":
            result = _check_evidence(args)
        elif args.command == "build-crosswalk":
            result = build_crosswalk(args.selected_source_root, args.out)
        elif args.command == "attach-check":  # pragma: no cover - live only
            result = _attach_live(args)
        else:
            crosswalk = (
                parse_crosswalk(_load(args.crosswalk, "crosswalk"))
                if args.crosswalk
                else None
            )
            result = verify_run(args.run_dir, crosswalk=crosswalk)
    except (DriverError, SchwabCaptureError) as exc:
        print(json.dumps({"error": str(exc)}, sort_keys=True))
        return 2
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
