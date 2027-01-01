"""The Schwab ledger spec of one refresh from its captures: the chain that was run by hand.

    python tools/schwab_release_spec.py --run <verified driver run> --crosswalk <file> \
        --balances <zf capture dir> --previous <previous refresh folder> --cutoff <D> \
        --out <.../source-runs/refresh-YYYYMMDD> [--closes <official-closes dir>]

derive the cutoff-day NAV -> ingest -> declare the flat and sweep-only accounts -> keep the released NAV
history -> ``ledger-schwab-generation-spec-<D>-retained.json``.  Without ``--closes`` the held closes
are fetched.  Anything that was waived or left out is listed in ``<out>/warnings.txt``; nothing asks.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Sequence
import contextlib
import csv
from datetime import date, datetime
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Any, cast
from zoneinfo import ZoneInfo

import schwab_capture_ingest
from schwab_hand_export_import import merge_nav
import schwab_nav_derive

CASH_SYMBOL = "SWVXX"
INGEST_CONFIG = {
    "schema_version": 1,
    "price_ratio_tolerance": "0.02",
    "symbol_aliases": {"BRK/B": "BRK.B", "BRK.B": "BRK.B", "BRK-B": "BRK.B"},
    "cash_equivalent_symbols": [CASH_SYMBOL],
    "price_ratio_exceptions": {},
}


class ChainError(ValueError):
    pass


def _json(path: Path) -> dict[str, Any]:
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8-sig")))


def _write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(value, indent=1, sort_keys=True) + "\n"
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


@contextlib.contextmanager
def _quiet() -> Iterator[io.StringIO]:
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        yield said


def previous_spec(folder: Path) -> dict[str, Any]:
    """The last refresh's spec, its roots re-pointed at where that folder is now."""

    found = sorted(folder.glob("ledger-schwab-generation-spec-*-retained.json"))
    found = found or sorted(folder.glob("ledger-schwab-generation-spec-*.json"))
    if len(found) != 1:
        raise ChainError(f"{len(found)} previous Schwab specs in {folder}")
    spec = _json(found[0])
    for key, value in spec["roots"].items():
        _, hit, tail = value.replace("\\", "/").partition(f"/{folder.name}/")
        if hit:
            spec["roots"][key] = str(folder / tail)
    return spec


def base_of(spec: dict[str, Any]) -> dict[str, Any]:
    """The parts a new capture does not replace: crosswalk, baseline, manual sources."""

    base = json.loads(json.dumps(spec))
    for key in ("declared_empty_position_accounts", "derived_position_rows"):
        base.pop(key, None)
    for key in ("ingest-current", "ingest-nav", "ingest-terminal", "d-evidence"):
        base["roots"].pop(key, None)
    base["sources"] = [x for x in base["sources"] if not x["role"].startswith("WCH_")]
    return cast(dict[str, Any], base)


def fetch_closes(run: Path, cutoff: str, out: Path) -> Path:
    import yahoo_fetch_driver

    config = out / "prepare" / "held-config.json"
    _write(
        config,
        {
            "cutoff": cutoff,
            "groups": [
                {
                    "group_id": "held-closes",
                    "kind": "yfinance",
                    "symbols_from": "schwab-positions",
                    "exclude_symbols": [CASH_SYMBOL],
                    "start_offset_days_before_through": 60,
                    "interval": "1d",
                    "through": "cutoff",
                    "datasets": ["history"],
                    "min_rows": 5,
                    "max_missing_weekdays": 3,
                    "official_closes": {},
                }
            ],
            "limits": {
                "batch_size": 20,
                "retry_attempts": 1,
                "retry_backoff_seconds": 2.0,
                "threads": 1,
                "timeout_seconds": 60,
            },
        },
    )
    run_id = f"R{cutoff.replace('-', '')}-HELD"
    argv = ["fetch", "--config", str(config), "--stage-root", str(out / "yahoo")]
    argv += ["--run-id", run_id, "--cutoff", cutoff]
    argv += ["--schwab-positions", str(run / "normalized" / "positions.json")]
    with _quiet() as said:
        code = yahoo_fetch_driver.main(argv)
    if code:
        raise ChainError(f"held closes: {said.getvalue()[-600:]}")
    return out / "yahoo" / run_id / "official-closes"


def prior_day(closes: Path, cutoff: str) -> str:
    days: set[str] = set()
    for path in closes.glob("*_yahoo_daily.csv"):
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = csv.reader(handle)
            column = [h.lower() for h in next(rows)].index("date")
            days |= {row[column][:10] for row in rows if row}
    before = [d for d in days if d < cutoff]
    if not before:
        raise ChainError("the closes hold no day before the cutoff")
    return max(before)


def derive(
    command: str,
    run: Path,
    crosswalk: Path,
    closes: Path,
    cutoff: str,
    extra: Sequence[str],
    warnings: list[str],
) -> None:
    """``derive`` or ``declare``; a prior-day closure refusal for a named account is waived and listed."""

    argv = [command, "--run-dir", str(run), "--crosswalk", str(crosswalk)]
    argv += ["--closes-dir", str(closes), "--day", cutoff]
    argv += ["--prior-day", prior_day(closes, cutoff), *extra]
    waived: list[str] = []
    while True:
        with _quiet() as printed:
            code = schwab_nav_derive.main(argv)
        said = printed.getvalue()
        if not code:
            return
        named = [
            a for a in re.findall(r"account-[0-9a-f]{16}", said) if a not in waived
        ]
        if "closure" not in said.lower() or not named:
            raise ChainError(f"{command}: {said.strip()[-600:]}")
        waived.append(named[0])
        argv += ["--waive-prior-closure", f"{named[0]}=unattended refresh"]
        warnings.append(f"Schwab: prior-day closure waived for {named[0]}")


def _pin(folder: Path, relative: str, artifact_id: str) -> dict[str, Any]:
    body = (folder / relative).read_bytes()
    return {
        "artifact_id": artifact_id,
        "expected_sha256": hashlib.sha256(body).hexdigest(),
        "expected_size_bytes": len(body),
        "relative_path": relative,
        "root_id": "d-evidence",
    }


def declare_accounts(
    spec: dict[str, Any],
    previous: dict[str, Any],
    run: Path,
    balances: Path,
    cutoff: str,
    out: Path,
    warnings: list[str],
) -> int:
    """Flat accounts and sweep-only accounts, the same ones the last release declared, if still so."""

    manifest = _json(run / "manifest.json")
    finished = datetime.fromisoformat(manifest["finished_at_utc"])
    finished = finished.astimezone(ZoneInfo("America/New_York"))
    day = finished.date().isoformat()
    holdings = _json(run / "raw" / "holdings.v2.json")["accounts"]
    external = {
        r["internal_account_id"]: str(r["external_account_id"])
        for r in spec["crosswalk"]
    }
    evidence = out / "evidence"
    spec["roots"]["d-evidence"] = str(evidence)

    def rows_of(account: str) -> list[dict[str, Any]]:
        found = next(
            a for a in holdings if str(a["accountId"]).endswith(external[account])
        )
        return [r for g in found["groupedPositions"] for r in g["holdingsRows"]]

    def keep(account: str) -> tuple[str, str]:
        suffix = external[account][-3:]
        name = f"schwab-balances-{suffix}.txt"
        source = next(balances.rglob(name), None)
        if source is None:
            raise ChainError(f"no {name} under {balances}")
        relative = f"balances/schwab-balances-{suffix}-zf-{day.replace('-', '')}.txt"
        (evidence / "balances").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, evidence / relative)
        return suffix, relative

    empty, derived = [], []
    for entry in previous.get("declared_empty_position_accounts", []):
        account = entry["account_id"]
        if any(r.get("dataSymbol") for r in rows_of(account)):
            warnings.append(f"Schwab: {account} is no longer flat; not declared empty")
            continue
        suffix, relative = keep(account)
        pin = _pin(
            evidence, relative, f"evidence/schwab-zf-{day}/balances-{suffix}.txt"
        )
        statement = (
            f"Schwab balances page captured {day} ET for the {cutoff} cutoff; driver run "
            f"{run.name} holdings.v2 shows the account flat"
        )
        empty.append(dict(pin, account_id=account, statement=statement))
    for entry in previous.get("derived_position_rows", []):
        account = entry["account_id"]
        rows = rows_of(account)
        if sorted(str(r.get("dataSymbol")) for r in rows) != ["None", CASH_SYMBOL]:
            warnings.append(f"Schwab: {account} is no longer sweep only; not derived")
            continue
        suffix, relative = keep(account)
        export = f"positions-export/positions-{suffix}-from-driver-run-holdings-v2.csv"
        _export(evidence / export, suffix, rows, finished)
        derived.append(
            {
                "account_id": account,
                "balances": _pin(
                    evidence,
                    relative,
                    f"evidence/schwab-zf-{day}/balances-{suffix}.txt",
                ),
                "capture_date": day,
                "cutoff": cutoff,
                "earlier_balances": [],
                "export": _pin(
                    evidence,
                    export,
                    f"evidence/schwab-live-{day}/positions-{suffix}.csv",
                ),
                "history_through": day,
            }
        )
    spec["declared_empty_position_accounts"] = empty
    spec["derived_position_rows"] = derived
    return len(derived)


def _export(
    path: Path, suffix: str, rows: list[dict[str, Any]], finished: datetime
) -> None:
    """The positions page as Schwab exports it, from the run's own holdings rows."""

    swept = next(r for r in rows if r.get("dataSymbol") == CASH_SYMBOL)
    cash = next(r for r in rows if r.get("dataSymbol") is None)
    quantity, value = swept["qty"]["qty"], swept["marketValue"]["val"]
    money, end = cash["marketValue"]["val"], "\r\n"
    f = "{:,.2f}".format
    text = (
        f'"Positions for account Joint Tenant ...{suffix} as of '
        + f'{finished:%I:%M %p} ET, {finished:%Y/%m/%d}"'
        + end * 2
        + '"Symbol","Description","Qty (Quantity)","Price","Mkt Val (Market Value)","Asset Type",'
        + end
        + f'"{CASH_SYMBOL}","SCHWAB PRIME ADVANTAGE MONEY INVESTOR","{f(quantity)}","1.00",'
        + f'"${f(value)}","Cash and Money Market",'
        + end
        + f'"Cash & Cash Investments","--","--","--","${f(money)}","Cash and Money Market",'
        + end
        + f'"Positions Total","","--","--","${f(value + money)}","--",'
        + end
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(text.encode())


def retain_history(
    spec: dict[str, Any],
    previous: dict[str, Any],
    cutoff: str,
    out: Path,
    warnings: list[str],
) -> None:
    """The released NAV history wins; only later days come from this capture."""

    old_root = Path(previous["roots"]["ingest-nav"])
    target = out / "nav-retained"
    target.mkdir(parents=True)
    total, pins = 0, {}
    for path in sorted((out / "ingest" / "nav").glob("*.csv")):
        old = (old_root / path.name).read_bytes()
        kept = {
            r["date"]: r["account_value"]
            for r in csv.DictReader(old.decode().splitlines())
        }
        with path.open(encoding="utf-8", newline="") as handle:
            fresh = {
                date.fromisoformat(r["date"]): Decimal(r["account_value"])
                for r in csv.DictReader(handle)
            }
        series, conflicts = merge_nav(kept, fresh, cutoff=date.fromisoformat(cutoff))
        added = sorted(set(series) - set(kept))
        if added and added[0] <= max(kept):
            warnings.append(
                f"Schwab: {path.stem}: the capture backfills {added[0]}; not taken"
            )
            added = [d for d in added if d > max(kept)]
        if max([*kept, *added]) != cutoff:
            raise ChainError(f"{path.stem}: NAV history does not reach {cutoff}")
        if conflicts:
            warnings.append(
                f"Schwab: {path.stem}: {len(conflicts)} day(s) differ from the released value, "
                "released kept"
            )
        rows = "".join(f"{path.stem},{path.stem},{d},{series[d]}\n" for d in added)
        payload = old + rows.encode()
        (target / path.name).write_bytes(payload)
        total += len(kept) + len(added)
        pins[path.name] = (hashlib.sha256(payload).hexdigest(), len(payload))

    changed = []

    def repin(node: object) -> None:
        if isinstance(node, dict):
            if node.get("root_id") == "ingest-nav":
                pin = pins[node["relative_path"].split("/")[-1]]
                node["expected_sha256"], node["expected_size_bytes"] = pin
                node["as_of_date"] = cutoff
                changed.append(node)
            for value in node.values():
                repin(value)
        elif isinstance(node, list):
            for value in node:
                repin(value)

    repin(spec)
    if len(changed) != len(pins):
        raise ChainError(f"{len(changed)} NAV sources for {len(pins)} files")
    spec["roots"]["ingest-nav"] = str(target)
    spec["baseline"]["nav_count"] = total


def build(args: argparse.Namespace) -> list[str]:
    run, out, cutoff = args.run.resolve(), args.out.resolve(), args.cutoff
    warnings: list[str] = []
    prepare = out / "prepare"
    prepare.mkdir(parents=True)
    previous = previous_spec(args.previous.resolve())
    closes = args.closes or fetch_closes(run, cutoff, out)
    record = prepare / "schwab-nav-derivation.json"
    derive(
        "derive",
        run,
        args.crosswalk,
        closes,
        cutoff,
        ["--out", str(record)],
        warnings,
    )
    _write(prepare / "spec-base.json", base_of(previous))
    _write(prepare / "ingest-config.json", INGEST_CONFIG)
    composed = prepare / "spec-ingest-composed.json"
    argv = ["ingest", str(run), "--crosswalk", str(args.crosswalk), "--cutoff", cutoff]
    argv += ["--official-closes-dir", str(closes)]
    argv += ["--config", str(prepare / "ingest-config.json")]
    argv += ["--output-root", str(out / "ingest")]
    argv += ["--base-spec", str(prepare / "spec-base.json")]
    argv += ["--spec-out", str(composed), "--derivation-record", str(record)]
    with _quiet() as printed:
        code = schwab_capture_ingest.main(argv)
    said = printed.getvalue()
    if code or not composed.is_file():
        raise ChainError(f"ingest: {said.strip()[-600:]}")
    spec = _json(composed)
    derived = declare_accounts(
        spec, previous, run, args.balances, cutoff, out, warnings
    )
    day = cutoff
    accounts = _json(run / "transactions" / "manifest.json")["accounts"]
    held = _json(out / "ingest" / "current" / "current-snapshot.json")["positions"]
    nav = 0
    for path in (out / "ingest" / "nav").glob("*.csv"):
        with path.open(encoding="utf-8", newline="") as handle:
            nav += sum(1 for _ in csv.DictReader(handle))
    spec["baseline"] = {
        "account_count": len(accounts),
        "nav_count": nav,
        "position_count": len(held) + derived,
        "transaction_count": sum(a["transaction_count"] for a in accounts.values()),
    }
    name = f"ledger-schwab-generation-spec-{day}"
    _write(out / f"{name}.json", spec)
    retain_history(spec, previous, cutoff, out, warnings)
    try:
        extra = ["--out", str(out / "schwab-finality.json")]
        extra += ["--derivation", str(record), "--spec", str(out / f"{name}.json")]
        derive("declare", run, args.crosswalk, closes, cutoff, extra, warnings)
    except ChainError as exc:
        warnings.append(f"Schwab: finality evidence not written: {exc}")
    # last: its presence is what says the chain finished
    _write(out / f"{name}-retained.json", spec)
    return warnings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    for flag in ("run", "crosswalk", "balances", "previous", "out"):
        parser.add_argument(f"--{flag}", type=Path, required=True)
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--closes", type=Path)
    args = parser.parse_args(argv)
    try:
        warnings = build(args)
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        print(f"schwab-release-spec: FAIL: {type(exc).__name__}: {str(exc)[:700]}")
        return 1
    for line in warnings:
        print(f"WARNING {line}")
    (args.out / "warnings.txt").write_text(
        "".join(f"{line}\n" for line in warnings), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
