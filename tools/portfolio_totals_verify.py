"""Independent re-derivation of the portfolio-level report totals (issue 593).

The producer (``portfolio_totals``) builds ``portfolio_twr_cumulative``,
``portfolio_mwr_annualised`` and ``capital_reconciliation`` from the in-memory
verified manifest.  This module reads only the bytes a candidate carries (the
published report JSON, the bound epoch manifest and the current-epoch
crosswalk) and re-derives every figure by a different route:

* capital: a per-account chain view built from the governed events, which must
  agree with the producer's per-epoch lines and with the named components;
* MWR: its own bisection on the net present value, not the ledger's XIRR;
* TWR: the index path's first and last point, and an own boundary-aligned
  summed-value composite of the epoch traces.

It imports nothing from the producer, so a defect shared by construction cannot
agree with itself.  Any disagreement raises ``PortfolioTotalsVerificationError``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal, localcontext
from typing import Any

PRECISION = 100
RATE_TOLERANCE = Decimal("1e-15")
TOTAL_KEYS = (
    "portfolio_twr_cumulative",
    "portfolio_mwr_annualised",
    "capital_reconciliation",
    "portfolio_money_hwm",
)
OPENING_AND_FLOW_CLASSES = (
    "OPENING_CONTRIBUTED_BASIS",
    "EXTERNAL_CONTRIBUTION",
    "EXTERNAL_WITHDRAWAL",
    "INTERNAL_TRANSFER",
)
FLOW_CLASSES = (
    "OPENING_CONTRIBUTED_BASIS",
    "EXTERNAL_CONTRIBUTION",
    "EXTERNAL_WITHDRAWAL",
)


class PortfolioTotalsVerificationError(ValueError):
    """The published totals differ from the independent re-derivation."""


def _fail(message: str) -> PortfolioTotalsVerificationError:
    return PortfolioTotalsVerificationError(f"portfolio totals: {message}")


def _d(value: object) -> Decimal:
    return Decimal(str(value))


def _text(value: Decimal) -> str:
    rendered = format(value, "f")
    if "." in rendered:
        rendered = rendered.rstrip("0").rstrip(".")
    return "0" if rendered in {"", "-0"} else rendered


def _event_class(event: Mapping[str, Any]) -> str:
    return str(event.get("effective_classification") or event["classification"])


def included_rows(
    manifest: Mapping[str, Any], crosswalk: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """The manifest rows of the current product epochs the crosswalk includes.

    A derived sleeve epoch (#567) has no crosswalk row: its account is not one
    the crosswalk names, and its strategy is one the crosswalk includes (the
    sleeve stands for its residual parent's epoch).  A derived epoch of any
    other strategy is retained history and no part of the product totals.
    """

    wanted = {
        (r["account_id"], r["strategy_id"], r["effective_start"], r["effective_end"])
        for r in crosswalk["rows"]
        if r["product_epoch_disposition"] == "INCLUDED_PRODUCT_EPOCH"
    }
    product_strategies = {key[1] for key in wanted}
    crosswalk_accounts = {r["account_id"] for r in crosswalk["rows"]}
    return [
        row
        for row in manifest["rows"]
        if (
            row.get("account_id"),
            row.get("strategy_id"),
            row.get("effective_start"),
            row.get("effective_end"),
        )
        in wanted
        or (
            row.get("account_id") not in crosswalk_accounts
            and row.get("strategy_id") in product_strategies
        )
    ]


# --------------------------------------------------------------- capital


def _check_perimeter_restatement(
    block: Mapping[str, Any], custody: Mapping[str, Any] | None
) -> None:
    """A published restatement memo agrees with the custody block it names."""

    memo = block.get("memo")
    published = memo.get("perimeter_restatement") if isinstance(memo, Mapping) else None
    if published is None:
        return
    value_of: dict[str, Decimal] = {}
    for item in (custody or {}).get("strategies") or []:
        value = item.get("current_value") or {}
        if item.get("scope") == "SYSTEMATIC" and value.get("status") == "AVAILABLE":
            value_of[item["strategy_id"]] = _d(value["value"])
    lines = published.get("lines") if isinstance(published, Mapping) else None
    if not isinstance(lines, list) or not lines:
        raise _fail("capital_reconciliation perimeter restatement has no lines")
    total = Decimal(0)
    for line in lines:
        strategy = line.get("strategy_id")
        difference = _d(line.get("sleeve_value_usd")) - _d(
            line.get("account_basis_value_usd")
        )
        if (
            value_of.get(strategy) != _d(line.get("sleeve_value_usd"))
            or _d(line.get("difference_usd")) != difference
        ):
            raise _fail(
                f"capital_reconciliation perimeter restatement line differs: {strategy}"
            )
        total += difference
    if _d(published.get("difference_usd")) != total:
        raise _fail("capital_reconciliation perimeter restatement total differs")


def _check_perimeter_remainder(
    block: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    hwm_summary: Mapping[str, Any],
    custody: Mapping[str, Any] | None,
    cutoff: str,
) -> None:
    """The memo line between the governed perimeter value and the open epochs."""

    memo = block.get("memo")
    published = memo.get("perimeter_remainder") if isinstance(memo, Mapping) else None
    perimeter = hwm_summary.get("governed_perimeter_value_usd")
    open_by_strategy: dict[str, Decimal] = defaultdict(Decimal)
    open_current = Decimal(0)
    for r in rows:
        if r["end"] == cutoff:
            open_by_strategy[r["strategy_id"]] += _d(r["current_value"])
            open_current += _d(r["current_value"])
    amount = None if perimeter is None else _d(perimeter) - open_current
    if amount is None or abs(amount) <= Decimal("1e-18"):
        if published is not None:
            raise _fail(
                "capital_reconciliation names a perimeter remainder that is zero"
            )
        return
    if not isinstance(published, Mapping):
        raise _fail(
            "capital_reconciliation does not name the "
            f"{_text(amount)} USD between the governed perimeter value and the open epochs"
        )
    for field, expected in (
        ("component_id", "RESIDUAL_PARENT_REMAINDER_NOT_IN_PRODUCT_EPOCHS"),
        ("amount_usd", _text(amount)),
        ("governed_perimeter_value_usd", _text(_d(perimeter))),
        ("current_of_open_epochs_usd", _text(open_current)),
        ("in_difference_usd", False),
    ):
        if published.get(field) != expected:
            raise _fail(f"capital_reconciliation perimeter remainder {field} differs")
    expected_lines: dict[str, Decimal] = {}
    for item in (custody or {}).get("strategies") or []:
        value = item.get("current_value") or {}
        if item.get("scope") != "SYSTEMATIC" or value.get("status") != "AVAILABLE":
            continue
        strategy = item["strategy_id"]
        gap = _d(value["value"]) - open_by_strategy.get(strategy, Decimal(0))
        if abs(gap) > Decimal("1e-18"):
            expected_lines[strategy] = gap
    lines = published.get("lines")
    if (
        not isinstance(lines, list)
        or {line.get("strategy_id"): _d(line.get("amount_usd")) for line in lines}
        != expected_lines
    ):
        raise _fail("capital_reconciliation perimeter remainder lines differ")
    if _d(published.get("unattributed_to_a_strategy_usd")) != amount - sum(
        expected_lines.values(), Decimal(0)
    ):
        raise _fail("capital_reconciliation perimeter remainder unattributed differs")


def _epoch_line(row: Mapping[str, Any]) -> dict[str, Any]:
    gain, value = row.get("gain"), row.get("current_value")
    return {
        "account_id": row.get("account_id"),
        "strategy_id": row.get("strategy_id"),
        "effective_start": row.get("effective_start"),
        "effective_end": row.get("effective_end"),
        "status": row.get("status"),
        "lifecycle_state": row.get("lifecycle_state"),
        "gain_usd": None if gain is None else _text(_d(gain)),
        "current_value_usd": None if value is None else _text(_d(value)),
    }


def _check_epoch_set(
    block: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    manifest_rows: Sequence[Mapping[str, Any]],
) -> None:
    """The epoch-by-epoch account of the report's epochs against the manifest."""

    published = block.get("epoch_set")
    if not isinstance(published, Mapping):
        raise _fail("capital_reconciliation.epoch_set is absent")
    keys = {(r["account_id"], r["strategy_id"], r["effective_start"]) for r in rows}
    inside = [_epoch_line(r) for r in rows]
    outside = [
        _epoch_line(r)
        for r in manifest_rows
        if (r.get("account_id"), r.get("strategy_id"), r.get("effective_start"))
        not in keys
    ]

    def order(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            lines,
            key=lambda x: (x["effective_start"], x["account_id"], x["strategy_id"]),
        )

    def gain(lines: list[dict[str, Any]]) -> str:
        with localcontext() as context:
            context.prec = PRECISION
            return _text(
                sum((_d(x["gain_usd"]) for x in lines if x["gain_usd"]), Decimal(0))
            )

    for field, expected in (
        ("report_epoch_count", len(inside)),
        ("manifest_row_count", len(inside) + len(outside)),
        ("gain_of_report_epochs_usd", gain(inside)),
        ("gain_of_outside_report_epochs_usd", gain(outside)),
        ("report_epochs", order(inside)),
        ("outside_report_epochs", order(outside)),
    ):
        if published.get(field) != expected:
            raise _fail(f"capital_reconciliation.epoch_set.{field} differs")
    if published["gain_of_report_epochs_usd"] != block["gain_of_report_epochs_usd"]:
        raise _fail("epoch_set report gain differs from the gain of all epochs")


def _check_capital(
    block: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    capital: Mapping[str, Any],
    cutoff: str,
    hwm_summary: Mapping[str, Any] | None = None,
    custody: Mapping[str, Any] | None = None,
    manifest_rows: Sequence[Mapping[str, Any]] | None = None,
) -> None:
    if block.get("status") != "RECONCILED":
        # Only the producer's named unavailability reasons may stand in for a
        # reconciliation, and only when the closure inputs are really absent
        # or inconsistent; a reconcilable perimeter must be published.
        epochs = capital.get("required_epochs") or []
        keys = {
            (e.get("account_id"), e["strategy_id"], e["effective_start"])
            for e in epochs
        }
        row_keys = {
            (r["account_id"], r["strategy_id"], r["effective_start"]) for r in rows
        }
        reconcilable = (
            bool(capital.get("events"))
            and all(r.get("status") == "OK" for r in rows)
            and keys == row_keys
            and len(row_keys) == len(rows)
        )
        if reconcilable:
            raise _fail(
                "capital_reconciliation is unavailable for a reconcilable perimeter"
            )
        return
    with localcontext() as context:
        context.prec = PRECISION
        gains = sum((_d(r["gain"]) for r in rows), Decimal(0))
        open_current = sum(
            (_d(r["current_value"]) for r in rows if r["end"] == cutoff), Decimal(0)
        )
        derived = open_current - gains
        governed = _d(capital["current_aggregate_usd"])
        for field, expected in (
            ("current_of_open_epochs_usd", open_current),
            ("gain_of_report_epochs_usd", gains),
            (
                "gain_of_all_epochs_usd",
                gains
                + sum(
                    (
                        _d(r["gain"])
                        for r in manifest_rows or []
                        if r.get("gain") is not None
                        and (r["account_id"], r["strategy_id"], r["effective_start"])
                        not in {
                            (x["account_id"], x["strategy_id"], x["effective_start"])
                            for x in rows
                        }
                    ),
                    Decimal(0),
                ),
            ),
            ("derived_total_net_capital_usd", derived),
            ("governed_invested_capital_usd", governed),
            ("difference_usd", derived - governed),
        ):
            if block.get(field) != _text(expected):
                raise _fail(
                    f"capital_reconciliation.{field} differs from the re-derivation"
                )
        if block.get("residual_usd") != "0":
            raise _fail("capital_reconciliation residual is not zero")
        _check_perimeter_remainder(block, rows, hwm_summary or {}, custody, cutoff)
        _check_perimeter_restatement(block, custody)
        if manifest_rows is not None:
            _check_epoch_set(block, rows, manifest_rows)
        if block.get("open_epoch_count") != sum(1 for r in rows if r["end"] == cutoff):
            raise _fail("capital_reconciliation open epoch count differs")
        if block.get("epoch_count") != len(rows):
            raise _fail("capital_reconciliation epoch count differs")
        components = block.get("components")
        if not isinstance(components, list):
            raise _fail("capital_reconciliation components are absent")
        total = sum((_d(c["amount_usd"]) for c in components), Decimal(0))
        if total != derived - governed:
            raise _fail(
                "capital_reconciliation components do not sum to the difference: "
                f"{_text(total)} against {_text(derived - governed)}"
            )
        # Independent chain view: per account, derived chain value against the
        # governed chain balance, taken from the events themselves.
        account_of_epoch = {
            e["epoch_id"]: e.get("account_id") for e in capital["required_epochs"]
        }
        governed_by_account: dict[Any, Decimal] = defaultdict(Decimal)
        transition_by_account: dict[Any, Decimal] = defaultdict(Decimal)
        for event in capital["events"]:
            account = account_of_epoch.get(event["epoch_id"])
            amount = _d(event["invested_capital_effect_usd"])
            governed_by_account[account] += amount
            if _event_class(event) not in OPENING_AND_FLOW_CLASSES:
                transition_by_account[account] += amount
        derived_by_account: dict[Any, Decimal] = defaultdict(Decimal)
        for r in rows:
            derived_by_account[r["account_id"]] -= _d(r["gain"])
            if r["end"] == cutoff:
                derived_by_account[r["account_id"]] += _d(r["current_value"])
        if sum(governed_by_account.values(), Decimal(0)) != governed:
            raise _fail("governed events do not sum to the governed invested capital")
        lines_by_account: dict[Any, Decimal] = defaultdict(Decimal)
        for component in components:
            for line in component["lines"]:
                lines_by_account[line["account_id"]] += _d(line["amount_usd"])
        for account in set(derived_by_account) | set(governed_by_account):
            chain = derived_by_account[account] - governed_by_account[account]
            published = lines_by_account[account] - transition_by_account[account]
            if chain != published:
                raise _fail(
                    f"capital_reconciliation lines for {account} give {_text(published)} "
                    f"but the chain difference is {_text(chain)}"
                )
        other = sum(
            (
                _d(e["invested_capital_effect_usd"])
                for e in capital["events"]
                if _event_class(e)
                not in {
                    "OPENING_CONTRIBUTED_BASIS",
                    "EXTERNAL_CONTRIBUTION",
                    "EXTERNAL_WITHDRAWAL",
                    "INTERNAL_TRANSFER",
                    "PREDECESSOR_TRANSITION",
                }
            ),
            Decimal(0),
        )
        transitions = sum(transition_by_account.values(), Decimal(0)) - other
        by_id = {c["component_id"]: c for c in components}
        for component_id, adjustment in (
            ("EPOCH_HANDOFF_BOUNDARY_NAV_GAP", -transitions),
            ("OTHER_GOVERNED_EVENT_CLASSES", -other),
        ):
            component = by_id.get(component_id)
            if component is None:
                raise _fail(f"capital_reconciliation lacks {component_id}")
            lines = sum((_d(x["amount_usd"]) for x in component["lines"]), Decimal(0))
            if _d(component["amount_usd"]) != lines + adjustment:
                raise _fail(
                    f"{component_id} differs from its lines and governed events"
                )
        for component in components:
            if component["component_id"] in {
                "EPOCH_HANDOFF_BOUNDARY_NAV_GAP",
                "OTHER_GOVERNED_EVENT_CLASSES",
            }:
                continue
            lines = sum((_d(x["amount_usd"]) for x in component["lines"]), Decimal(0))
            if _d(component["amount_usd"]) != lines:
                raise _fail(f"{component['component_id']} differs from its lines")


# ------------------------------------------------------------------- MWR


def _npv(flows: Sequence[tuple[date, Decimal]], rate: Decimal) -> Decimal:
    origin = flows[0][0]
    return sum(
        (
            amount
            / (Decimal(1) + rate) ** (Decimal((day - origin).days) / Decimal(365))
            for day, amount in flows
        ),
        Decimal(0),
    )


def _bracket(
    flows: Sequence[tuple[date, Decimal]],
) -> tuple[Decimal, Decimal, Decimal] | None:
    """A sign-changing rate interval, widened by powers of ten on both sides."""

    candidates_low = [
        Decimal(-1) + Decimal(10) ** -exponent for exponent in (9, 20, 40)
    ]
    candidates_high = [Decimal(10) ** exponent for exponent in (3, 6, 12, 24, 40)]
    for low in candidates_low:
        f_low = _npv(flows, low)
        for high in candidates_high:
            f_high = _npv(flows, high)
            if f_low == 0:
                return low, low, f_low
            if f_high == 0:
                return high, high, f_high
            if (f_low < 0) != (f_high < 0):
                return low, high, f_low
    return None


def _solve_rate(flows: Sequence[tuple[date, Decimal]]) -> Decimal | None:
    found = _bracket(flows)
    if found is None:
        return None
    low, high, f_low = found
    if low == high:
        return low
    for _ in range(400):
        middle = (low + high) / 2
        if middle in (low, high):
            break  # the midpoint is an end again: at this precision the bracket cannot move any more
        f_middle = _npv(flows, middle)
        if (f_middle < 0) == (f_low < 0):
            low, f_low = middle, f_middle
        else:
            high = middle
    return (low + high) / 2


def _check_mwr(
    block: Mapping[str, Any],
    capital: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    hwm_summary: Mapping[str, Any],
    cutoff: str,
    custody: Mapping[str, Any] | None = None,
) -> None:
    with localcontext() as context:
        context.prec = 50
        net: dict[date, Decimal] = defaultdict(Decimal)
        for event in capital.get("events") or []:
            if _event_class(event) in FLOW_CLASSES:
                net[date.fromisoformat(event["date"])] -= _d(
                    event["invested_capital_effect_usd"]
                )
        flows = sorted((day, amount) for day, amount in net.items() if amount != 0)
        end = date.fromisoformat(cutoff)
        perimeter = hwm_summary.get("governed_perimeter_value_usd")
        open_current = sum(
            (_d(r["current_value"]) for r in rows if r["end"] == cutoff), Decimal(0)
        )
        terminal = _d(perimeter) if perimeter is not None else None
        if terminal is not None and abs(terminal - open_current) > Decimal("1e-18"):
            # the perimeter and the open epochs are on different bases: the refusal
            # names both values (the capital_reconciliation memo names the difference)
            for field, expected in (
                ("status", "UNAVAILABLE"),
                ("reason", "PERIMETER_VALUE_BASIS_MISMATCH"),
                ("governed_perimeter_value_usd", _text(terminal)),
                ("current_of_open_epochs_usd", _text(open_current)),
                ("difference_usd", _text(terminal - open_current)),
            ):
                if block.get(field) != expected:
                    raise _fail(
                        f"portfolio_mwr_annualised {field} differs for a perimeter "
                        "value on a different basis than the open epochs"
                    )
            return
        justified = (
            not flows
            or terminal is None
            or abs(terminal - open_current) > Decimal("1e-18")
            or end <= flows[0][0]
        )
        if not justified:
            assert terminal is not None
            amounts = [amount for _day, amount in [*flows, (end, terminal)]]
            changes = sum(
                1
                for a, b in zip(amounts, amounts[1:], strict=False)
                if (a < 0) != (b < 0)
            )
            # One chronological sign change proves a unique root: an
            # unavailable block is then only justified if no root exists.
            if changes == 1 and _solve_rate([*flows, (end, terminal)]) is not None:
                if block.get("status") != "AVAILABLE":
                    raise _fail(
                        "portfolio_mwr_annualised is unavailable although the "
                        "governed flows have a unique root"
                    )
        if block.get("status") != "AVAILABLE":
            return
        if terminal is None or abs(terminal - open_current) > Decimal("1e-18"):
            raise _fail(
                "portfolio_mwr_annualised is available but the perimeter value differs"
            )
        # cash of closed strategies, summed from its own member accounts
        cash = sum(
            (
                _d(member["value"]["value"])
                for member in ((custody or {}).get("unallocated_systematic") or {}).get(
                    "members", []
                )
            ),
            Decimal(0),
        )
        if block.get("unallocated_systematic_usd") != (_text(cash) if cash else None):
            raise _fail("portfolio_mwr_annualised unallocated cash differs")
        terminal += cash
        flows.append((end, terminal))
        days = (end - flows[0][0]).days
        if (
            block.get("window_start") != flows[0][0].isoformat()
            or block.get("window_end") != cutoff
            or block.get("window_days") != days
            or block.get("flow_count") != len(flows) - 1
            or block.get("terminal_value_usd") != _text(terminal)
        ):
            raise _fail("portfolio_mwr_annualised window or flows differ")
        rate = _solve_rate(flows)
        if rate is None:
            raise _fail("portfolio_mwr_annualised has no independent root")
        equivalent = (Decimal(1) + rate) ** (Decimal(days) / Decimal(365)) - 1
        tolerance = RATE_TOLERANCE * max(Decimal(1), abs(equivalent))
        if abs(_d(block["window_equivalent_cumulative"]) - equivalent) > tolerance:
            raise _fail("portfolio_mwr_annualised window equivalent differs")
        if days >= 365:
            if block.get("value") is None or abs(
                _d(block["value"]) - rate
            ) > RATE_TOLERANCE * max(Decimal(1), abs(rate)):
                raise _fail(
                    "portfolio_mwr_annualised value differs from the re-derivation"
                )
        elif block.get("value") is not None:
            raise _fail("portfolio_mwr_annualised is annualised under 365 days")


# ------------------------------------------------------------------- TWR


def _summed_epoch(rows: Sequence[Mapping[str, Any]]) -> tuple[str, Decimal | None]:
    """Each member's own factors linked over every stretch no member values across."""

    spans: list[tuple[str, date, date, Decimal, Decimal]] = []
    for r in rows:
        trace = r.get("observation_trace")
        if r.get("status") != "OK" or not trace or not trace.get("links"):
            continue
        member = f"{r['account_id']}|{r['strategy_id']}|{r['effective_start']}"
        for link in trace["links"]:
            capital = _d(link["base_nav"]) + _d(link["beginning_flow"])
            start, end = (
                date.fromisoformat(link["start_date"]),
                date.fromisoformat(link["end_date"]),
            )
            spans.append((member, start, end, capital, _d(link["factor"])))
    if not spans:
        return "UNAVAILABLE", None
    # walk the spans in start order: a stretch closes where nothing spans across
    stretches: list[list[tuple[str, date, date, Decimal, Decimal]]] = []
    reach: date | None = None
    for span in sorted(spans, key=lambda x: (x[1], x[2])):
        if reach is None or span[1] >= reach:
            stretches.append([])
            reach = span[2]
        stretches[-1].append(span)
        reach = max(reach, span[2])
    wealth = Decimal(1)
    for stretch in stretches:
        members: dict[str, list[tuple[date, Decimal, Decimal]]] = defaultdict(list)
        for member, _start, end, capital_, factor in stretch:
            members[member].append((end, capital_, factor))
        capital = value = Decimal(0)
        for links in members.values():
            links.sort()
            opening = links[0][1]
            if all(c > 0 for _e, c, _f in links):
                closing = opening
                for _e, _c, factor in links:
                    closing *= factor
            else:
                closing = opening + sum((c * f - c for _e, c, f in links), Decimal(0))
            capital += opening
            value += closing
        if capital == 0:
            continue
        wealth *= value / capital
    return "AVAILABLE", wealth - 1


def _verify_year_before(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def _verify_index_return_since(
    path: Sequence[Mapping[str, Any]], anchor: date, end_index: Decimal
) -> str | None:
    """Written from the definition: the index on the last date at or before the anchor,
    taken only when that date is within seven days of the anchor and the path ascends."""

    dates = [date.fromisoformat(item["as_of"]) for item in path]
    if any(later <= earlier for earlier, later in zip(dates, dates[1:])):
        return None
    candidates = [(day, item) for day, item in zip(dates, path) if day <= anchor]
    if not candidates:
        return None
    base_day, base_item = candidates[-1]
    base = _d(base_item["index"])
    if base <= 0 or (anchor - base_day).days > 7:
        return None
    return _text(end_index / base - 1)


def _check_twr(
    block: Mapping[str, Any],
    proof: Mapping[str, Any] | None,
    rows: Sequence[Mapping[str, Any]],
) -> None:
    if proof is None or proof.get("status") != "AVAILABLE":
        if block.get("status") != "UNAVAILABLE":
            raise _fail(
                "portfolio_twr_cumulative is published without an available proof"
            )
        return
    path = proof["index_path"]
    with localcontext() as context:
        context.prec = PRECISION
        first, last = path[0], path[-1]
        headline = _d(last["index"]) / _d(first["index"]) - 1
        start, end = (
            date.fromisoformat(first["as_of"]),
            date.fromisoformat(last["as_of"]),
        )
        if (
            block.get("status") != "AVAILABLE"
            or block.get("basis") != "GOVERNED_HWM_INDEX"
            or block.get("value") != _text(headline)
            or block.get("window_start") != start.isoformat()
            or block.get("window_end") != end.isoformat()
            or block.get("window_days") != (end - start).days
            or block.get("current_index") != _text(_d(last["index"]))
        ):
            raise _fail("portfolio_twr_cumulative differs from the governed HWM index")
        # the rate and the trailing windows (#904 item 1), re-derived from the path
        days = (end - start).days
        end_index = _d(last["index"])
        expected = {
            "annualised_act_365": (
                _text(
                    (end_index / _d(first["index"])) ** (Decimal(365) / Decimal(days))
                    - 1
                )
                if days >= 365
                else None
            ),
            "trailing_12_months": _verify_index_return_since(
                path, _verify_year_before(end), end_index
            ),
            "year_to_date": _verify_index_return_since(
                path, date(end.year - 1, 12, 31), end_index
            ),
        }
        for name, wanted in expected.items():
            if block.get(name) != wanted:
                raise _fail(
                    f"portfolio_twr_cumulative.{name} differs from the re-derivation"
                )
        summed = block["summed_epoch_twr"]
        status, value = _summed_epoch(rows)
        if summed["status"] != status:
            raise _fail("summed-epoch TWR availability differs from the re-derivation")
        if value is not None:
            if abs(_d(summed["value"]) - value) > Decimal("1e-30"):
                raise _fail("summed-epoch TWR differs from the re-derivation")
            if block["headline_minus_summed_epoch_twr"] != _text(
                _d(block["value"]) - _d(summed["value"])
            ):
                raise _fail("headline minus summed-epoch TWR differs")
        elif block["headline_minus_summed_epoch_twr"] is not None:
            raise _fail("a difference is published without a summed-epoch TWR")


def _manifest_rows(
    manifest: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> Sequence[Mapping[str, Any]]:
    found = manifest.get("rows")
    return found if isinstance(found, list) else rows


def _check_money_hwm(
    block: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]
) -> None:
    """The money figures against the ledger capital columns of every epoch."""

    ledger = Decimal(0)
    stated = Decimal(0)
    with localcontext() as context:
        context.prec = PRECISION
        for r in rows:
            if r.get("status") != "OK" or r.get("gain") is None:
                continue
            stated += _d(r["gain"])
            ledger += (
                _d(r["current_value"])
                - _d(r["opening_capital"])
                - _d(r["deposits"])
                - _d(r["internal_in"])
                + _d(r["external_withdrawals"])
                + _d(r["internal_out"])
            )
    if block.get("status") != "AVAILABLE":
        if stated:
            raise _fail("portfolio_money_hwm is absent although epochs have gains")
        return
    cent = Decimal("0.01")
    if abs(_d(block["epoch_gain_sum_usd"]) - stated) > cent:
        raise _fail("portfolio_money_hwm epoch gain sum differs from the epochs")
    if abs(stated - ledger) > cent and block["check_status"] != "WARN":
        raise _fail("portfolio_money_hwm hides a difference from ledger capital")
    gains = [_d(point["gain_usd"]) for point in block["path"]]
    peak, worst = gains[0], Decimal(0)
    for gain in gains:
        peak = max(peak, gain)
        worst = max(worst, peak - gain)
    for name, wanted in (
        ("current_gain_usd", gains[-1]),
        ("hwm_usd", peak),
        ("shortfall_usd", peak - gains[-1]),
        ("maximum_drawdown_usd", worst),
    ):
        # the path is published in cents
        if abs(_d(block[name]) - wanted) > cent:
            raise _fail(f"portfolio_money_hwm.{name} differs from its path")


def verify_portfolio_totals(
    report: Mapping[str, Any],
    manifest: Mapping[str, Any],
    crosswalk: Mapping[str, Any],
) -> None:
    """Re-derive the three totals from candidate bytes; raise on any difference."""

    capital = report.get("invested_capital")
    present = [key for key in TOTAL_KEYS if key in report]
    if capital is None:
        if present:
            raise _fail("totals are published without governed invested capital")
        return
    rows = included_rows(manifest, crosswalk)
    cutoff = crosswalk["calculation_cutoff_date"]
    if not rows:
        if present:
            raise _fail("totals are published without epoch rows")
        return
    if len(present) != len(TOTAL_KEYS):
        raise _fail("totals are absent although governed capital and epoch rows exist")
    _check_capital(
        report["capital_reconciliation"],
        rows,
        capital,
        cutoff,
        report.get("hwm_summary") or {},
        report.get("custody_current_capital"),
        manifest.get("rows") if isinstance(manifest.get("rows"), list) else None,
    )
    _check_mwr(
        report["portfolio_mwr_annualised"],
        capital,
        rows,
        report.get("hwm_summary") or {},
        cutoff,
        report.get("custody_current_capital"),
    )
    _check_twr(
        report["portfolio_twr_cumulative"],
        report.get("hwm_governed_proof"),
        _manifest_rows(manifest, rows),
    )
    _check_money_hwm(report["portfolio_money_hwm"], _manifest_rows(manifest, rows))
