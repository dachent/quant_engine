"""Write the mechanical inputs of a new release cycle from the previous run config and the cutoff.

One command; no date is typed into the code.  Everything comes from ``--previous-run`` (the last
committed run config and the files it names), the upstream downloads and generations named by the
other arguments, and ``--cutoff``.  Written under ``--out`` (normally the new world itself), each
file create-only:

  cycle-manifest.<name>.json
  in/quantbase-rollback-<cutoff>.json           the rows after the cutoff, which the ledger rolls back
  in/quantbase-position-closes-*                from the Yahoo pull
  in/account-financing-declaration-<cutoff>.json  previous facts, windows moved to the cutoff
  in/pred-spec-<mmdd>.json                      previous preparation spec on the new base bundle
  in/pred-ledger-spec-<yyyymmdd>.json           new FX generation, targets, zero-financing capture
  in/p123-ver-<mmdd>/version-evidence-<mmdd>.json  previous evidence repointed to the new generation
  <previous capture folder, redated>/zero-financing/      (with ``--zero-financing``)

Judgements are not made here.  The account facility facts, strategy evidence, admission policy and
the owner's cutoff instruction are carried or passed in.  Nothing here asks for a hand
declaration or a ruling: an unexpected case warns, and the downstream checks state the gap.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import csv
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from typing import Any

# statement and balance downloads; their newest capture day is the day of the balance snapshot
SNAPSHOT_SOURCES = ("composer_balance", "john_hancock_nav")
BUNDLES = {
    "factors": "in/public-factors",
    "sector": "in/sector",
    "style": "in/public-style",
}


class PrepareError(ValueError):
    pass


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _json(path: Path | str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _dump(value: Any, **options: Any) -> bytes:
    return json.dumps(value, indent=1, **options).encode()


class Cycle:
    def __init__(self, a: argparse.Namespace) -> None:
        self.a = a
        self.cutoff = a.cutoff
        self.tag = self.cutoff.replace("-", "")
        self.world: Path = a.world.resolve()
        self.out: Path = (a.out or a.world).resolve()
        self.previous = _json(a.previous_run)
        self.manifest = _json(self.previous["cycle_manifest"])
        self.previous_world = Path(self.previous["cycle_manifest"]).parent
        self.previous_cutoff = self.manifest["cutoff"]
        if self.cutoff <= self.previous_cutoff:
            raise PrepareError(
                f"cutoff {self.cutoff} is not after {self.previous_cutoff}"
            )
        self.written: list[Path] = []

    def write(self, rel: str, data: bytes) -> str:
        """Create ``rel`` under out; return the path later stages will see."""

        path = self.out / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if path.read_bytes() != data:
                raise PrepareError(f"{path} exists with other content")
        else:
            path.write_bytes(data)
        self.written.append(path)
        return (self.world / rel).as_posix()

    def snapshot_day(self) -> str:
        days = [
            str(_json(p).get("captured_on", ""))
            for source in SNAPSHOT_SOURCES
            for p in (self.a.evidence_root / source).glob("*/capture-manifest.json")
        ]
        day = max(days, default="")
        if day <= self.cutoff:
            raise PrepareError(
                "no balance-page capture after the cutoff in the evidence root"
            )
        return day

    def quantbase_rollback(self) -> None:
        import provider_ledger as ledger

        folder = self.a.quantbase_csv
        title = _json(self.previous["quantbase_rollback"])["fund_title"]
        snapshot = self.snapshot_day()

        def after(day: str) -> bool:
            return bool(self.cutoff < day <= snapshot)

        # Exactly the rows the ledger counts as after the cutoff; it rolls them back and
        # refuses a roll-back that does not close.
        with (folder / "volatis_strategy_rebalance_history.csv").open(
            encoding="utf-8-sig"
        ) as handle:
            rebalances = [
                {k: r[k].strip() for k in ("date", "symbol", "proportion")}
                for r in csv.DictReader(handle)
                if after(r["date"])
            ]
        activity = []
        with (folder / "account_activity.csv").open(encoding="utf-8-sig") as handle:
            for row in csv.DictReader(handle):
                day = ledger.quantbase_activity_day(row)
                if day is not None and after(day.isoformat()):
                    activity.append(
                        {
                            k: str(row.get(k) or "").strip()
                            for k in ("id", "activity_type", "symbol", "quantity")
                        }
                    )
        if rebalances or activity:
            print(
                f"WARNING: quantbase traded after {self.cutoff}: rolling back "
                f"{len(rebalances)} rebalance and {len(activity)} activity rows"
            )
        value = {
            "cutoff": self.cutoff,
            "snapshot_day": snapshot,
            "fund_title": title,
            "rebalances": rebalances,
            "activity": activity,
        }
        self.write(f"in/quantbase-rollback-{self.cutoff}.json", _dump(value))

    def position_closes(self) -> None:
        pins = []
        for old in _json(self.previous["quantbase_position_closes"]):
            symbol = old["symbol"]
            start = Path(old["path"]).read_text().split()[1][:10]
            found = list(
                self.a.yahoo_stage.glob(
                    f"*/artifacts/yahoo-qb-{symbol.lower()}-history.json"
                )
            )
            if len(found) != 1:
                raise PrepareError(f"{len(found)} Yahoo pulls for {symbol}")
            rows = [
                (x["Date"][:10], x["Close"])
                for x in _json(found[0])["rows"]
                if start <= x["Date"][:10] <= self.cutoff
            ]
            if not rows or rows[-1][0] != self.cutoff:
                raise PrepareError(f"{symbol} closes do not reach {self.cutoff}")
            data = "".join(
                ["date,close\n", *(f"{d},{c:.4f}\n" for d, c in rows)]
            ).encode()
            path = self.write(
                f"in/quantbase-position-closes-{symbol}-{self.tag}.csv", data
            )
            pins.append(
                {
                    "symbol": symbol,
                    "path": path,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size_bytes": len(data),
                }
            )
        self.write(f"in/quantbase-position-closes-{self.tag}.json", _dump(pins))

    def account_financing(self) -> None:
        value = _json(self.previous["account_roles"])
        before, day = value["as_of_date"], self.snapshot_day()
        value["as_of_date"] = self.cutoff
        for role in value["sleeve_roles"]:
            windows = role["admit_windows"]
            if not windows:
                continue
            if windows[-1]["end"] != before:
                # a closed window stays closed; days past it read as a gap downstream
                print(
                    f"WARNING: {role['sleeve_alias']}: window ends {windows[-1]['end']},"
                    f" not {before}; not extended"
                )
                continue
            windows[-1]["end"] = self.cutoff
            if role["nav_authority"] == "STATEMENT":
                role["evidence_ref"] += (
                    f"; value at the cutoff {self.cutoff} from the provider balance page "
                    f"captured {day}"
                )
        self.write(f"in/account-financing-declaration-{self.cutoff}.json", _dump(value))

    def prep_spec(self) -> None:
        source = Path(self.previous["predecessor_prep_spec"])
        old = self.previous_world.as_posix() + "/in/"
        base = self.a.base_dir.resolve().as_posix() + "/"
        names = set()

        def walk(x: Any) -> Any:
            if isinstance(x, list):
                return [walk(v) for v in x]
            if isinstance(x, str):
                value = x
                if x.startswith(old + "base-current"):
                    head = x[len(old) :].split("/", 1)
                    names.add(head[0])
                    value = base + (head[1] if len(head) > 1 else "")
                return value
            if not isinstance(x, dict):
                return x
            x = {k: walk(v) for k, v in x.items()}
            path = x.get("path")
            if isinstance(path, str) and path.startswith(base):
                x["sha256"] = _sha(Path(path))
                if "size_bytes" in x:
                    x["size_bytes"] = Path(path).stat().st_size
            return x

        value = walk(_json(source))
        if len(names) != 1:
            raise PrepareError(f"{source} names {len(names)} base bundles under {old}")
        self.write(
            f"in/pred-spec-{self.tag[4:]}.json",
            _dump(value, sort_keys=True) + b"\n",
        )

    def zero_financing(self) -> dict[str, str]:
        import zero_financing_statements as z

        # provider, account and folder are the previous capture's
        previous = _json(self.previous["predecessor_ledger_spec"])
        observed = previous["zero_financing_observations"]
        provider = observed["provider_id"]
        before = Path(observed["captures_dir"])
        accounts = {
            _json(p)["account_last3"] for p in before.glob(f"{provider}-capture-*.json")
        }
        account = self.a.zero_financing_account
        if not account:
            if len(accounts) != 1:
                raise PrepareError("name the account: --zero-financing-account")
            account = accounts.pop()
        source = self.a.zero_financing
        for line in (source / "SHA256SUMS.txt").read_text().splitlines():
            digest, name = line.split(maxsplit=1)
            if _sha(source / name.lstrip("*")) != digest:
                raise PrepareError(f"{source / name} differs from SHA256SUMS.txt")
        label = z.statement_label(provider, account)
        folder = before.relative_to(self.previous_world).as_posix()
        rel = folder.replace(self.previous_cutoff.replace("-", ""), self.tag)
        pages = (
            (
                f"{provider}-history-{account}.txt",
                f"{provider}-history-page-{label}.txt",
                "history",
            ),
            (
                f"{provider}-history-{account}.json",
                f"{provider}-history-{label}.json",
                "history",
            ),
            (
                f"{provider}-balances-{account}.json",
                f"{provider}-balances-{label}.json",
                "balances",
            ),
            (
                f"{provider}-balances-{account}.txt",
                f"{provider}-balances-page-{label}.txt",
                "balances",
            ),
        )
        files, kept = [], {}
        for src, name, kind in pages:
            data = (source / src).read_bytes()
            self.write(f"{rel}/{name}", data)
            kept[name] = hashlib.sha256(data).hexdigest()
            files.append(
                {
                    "name": name,
                    "sha256": kept[name],
                    "size_bytes": len(data),
                    "kind": kind,
                }
            )
        rows = _json(source / f"{provider}-history-{account}.json")[
            "brokerageTransactions"
        ]
        at = dt.datetime.fromtimestamp(
            max(
                int(x["captured_local_epoch"])
                for x in _json(source / "capture-records.json")
            ),
            dt.timezone.utc,
        )
        end = at.astimezone().date()
        # the whole month before the capture month, so a month-end charge is inside
        start = (end.replace(day=1) - dt.timedelta(days=1)).replace(day=1)
        transactions = []
        for row in rows:
            day = z.row_date(row["transactionDate"])
            if start <= day <= end:
                transactions.append(
                    {
                        "date": day.isoformat(),
                        "date_text": str(row["transactionDate"]),
                        "action": str(row["action"]),
                        "description": str(row.get("description", "")),
                        "symbol": str(row.get("symbol") or ""),
                        "amount": str(row["amount"]),
                    }
                )
        capture = {
            "schema_version": 1,
            "provider_id": provider,
            "account_last3": account,
            "captured_at_utc": at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "capture_date": end.isoformat(),
            "window_start": start.isoformat(),
            "window_end": end.isoformat(),
            "label": label,
            "transactions_reported_count": len(transactions),
            "transactions": transactions,
            "transactions_complete": True,
            "balances": self.margin_balances(provider, account),
            "raw_files": files,
        }
        data = _dump(capture) + b"\n"
        name = f"{provider}-capture-{label}.json"
        self.write(f"{rel}/{name}", data)
        kept[name] = hashlib.sha256(data).hexdigest()
        sums = "".join(f"{kept[n]} *{n}\n" for n in sorted(kept)).encode()
        self.write(f"{rel}/SHA256SUMS.txt", sums)
        folder = str(self.world / Path(rel))
        return {
            "captures_dir": folder,
            "captures_sums_path": str(Path(folder) / "SHA256SUMS.txt"),
            "captures_sums_sha256": hashlib.sha256(sums).hexdigest(),
        }

    def margin_balances(self, provider: str, account: str) -> dict[str, str]:
        """The balance subject to interest the page shows.  A non-zero one is recorded
        with a warning: the zero-financing rules then refuse to prove no borrowing."""

        page = self.a.zero_financing / f"{provider}-balances-{account}.txt"
        text = page.read_text(encoding="utf-8", errors="replace")
        found = re.search(r"Balance Subject to Interest\s+\$([\d,]+\.\d\d)(?!\d)", text)
        if not found:
            raise PrepareError(
                f"{page} shows no balance subject to interest: recapture"
            )
        value = found[1].replace(",", "")
        if value != "0.00":
            print(f"WARNING: {provider} shows {value} subject to interest")
        return {"margin_loan_balance": value, "balance_subject_to_interest": value}

    def driver_binding(self, provider: str) -> dict[str, str]:
        """This cutoff's capture-driver bundle, when the capture wrote one with a cash
        summary: the ledger proves each account's days from it."""

        path = (
            self.world
            / f"kept/data{provider.capitalize()}/source-runs/refresh-{self.tag}"
            / "ingest/ingest-binding.json"
        )
        if not path.is_file() or not (path.parent / "cash-summary.json").is_file():
            return {}
        return {"driver_binding_path": str(path), "driver_binding_sha256": _sha(path)}

    def wallet_replays(self) -> list[dict[str, Any]]:
        """The wallet-ledger replay pin from the newest capture run that has one, only when the
        replay closes: a run that does not prove zero financing is left reported, not fatal."""

        import zero_financing_replay as replay

        runs = sorted(
            self.world.glob("data*/output/*/csv/wallet_bills.csv"),
            key=lambda path: path.parents[1].name,
        )
        if not runs:
            return []
        table = runs[-1].parent
        manifest = table / "request_manifest.csv"
        if not manifest.is_file():
            return []
        # data<Provider>/output/<run>/csv
        provider = table.parents[2].name.removeprefix("data").lower()
        with manifest.open(encoding="utf-8-sig", newline="") as handle:
            credit = [
                row
                for row in csv.DictReader(handle)
                if row["endpoint"] == replay.CREDIT_ACCOUNTS_PATH
            ]
        if len(credit) != 1:
            return []
        paths = {name: table / name for name in replay.FILES}
        paths["credit-accounts-response.bin"] = (
            table.parent / "raw" / credit[0]["raw_relpath"]
        )
        if not all(path.is_file() for path in paths.values()):
            return []
        sha = _sha(paths["credit-accounts-response.bin"])
        cutoff = dt.date.fromisoformat(self.cutoff)
        try:
            replay.build(
                {name: path.read_bytes() for name, path in paths.items()},
                provider_id=provider,
                account_id="account-precheck",
                first_day=cutoff,
                cutoff=cutoff,
                credit_response_sha256=sha,
            )
        except replay.ReplayError as exc:
            print(f"{provider} zero-financing replay not pinned: {exc}")
            return []
        return [
            {
                "provider_id": provider,
                "files": {
                    name: {"path": str(path), "sha256": _sha(path)}
                    for name, path in paths.items()
                },
                "credit_response_sha256": sha,
            }
        ]

    def ledger_spec(self) -> None:
        value = _json(self.previous["predecessor_ledger_spec"])
        fx = self.a.fx_generation.resolve()
        value["portfolio_fx_rates"].update(
            generation_id=fx.name,
            catalog_sha256=_sha(fx / "catalog.json"),
            manifest_sha256=_sha(fx / "generation.json"),
            root=fx.parents[1].as_posix(),
        )
        observations = value["zero_financing_observations"]
        for key in (
            "captures_dir",
            "captures_sums_path",
            "captures_sums_sha256",
            "driver_binding_path",
            "driver_binding_sha256",
        ):
            observations.pop(key, None)
        observations.update(self.driver_binding(observations["provider_id"]))
        observations.pop("replays", None)
        replays = self.wallet_replays()
        if replays:
            observations["replays"] = replays
        targets = self.a.targets.resolve()
        value["strategy_inputs"].update(
            returns_path=targets.as_posix(), returns_sha256=_sha(targets)
        )
        if self.a.zero_financing:
            observations.update(self.zero_financing())
        self.write(f"in/pred-ledger-spec-{self.tag}.json", _dump(value))

    def version_evidence(self) -> None:
        reference = self.previous["selected_files"][
            "portfolio123_version_evidence_path"
        ]
        value = _json(
            self.previous_world / reference.removeprefix("world:").split("@")[0]
        )
        new = self.a.p123_generation.resolve()
        pins = {
            x["artifact_id"]: x["sha256"]
            for x in _json(new / "generation.json")["artifacts"]
        }
        prefix = "source/har-workspace/"
        for item in value["current_artifacts"]:
            name = item["artifact_id"]
            path = (
                self.a.har_root.resolve() / name[len(prefix) :]
                if name.startswith(prefix)
                else new / name
            )
            if _sha(path) != pins[name]:
                raise PrepareError(f"{path} is not the artifact the generation pins")
            item["path"] = path.as_posix()
        data = json.dumps(value, separators=(",", ":"), sort_keys=True) + "\n"
        day = self.tag[4:]
        self.write(f"in/p123-ver-{day}/version-evidence-{day}.json", data.encode())

    def cycle_manifest(self) -> None:
        a = self.a
        value = _json(self.previous["cycle_manifest"])
        now = dt.datetime.now(dt.timezone.utc)

        def carried(rel: str) -> str:
            path = self.world / rel
            if not path.exists():
                path = self.out / rel
                if not path.exists():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(self.previous_world / rel, path)
            return _sha(path)

        for part in value["cost_inputs"].values():
            rel = part["path"]["relative"]
            if carried(rel) != part["sha256"]:
                raise PrepareError(f"{rel} differs from the previous cycle's pin")
        for key, given in (
            ("strategy_evidence", a.strategy_evidence),
            ("epoch_admission_policy", a.epoch_policy),
        ):
            rel = given or value[key]["path"]["relative"]
            value[key] = {
                "path": {"root_key": "world", "relative": rel},
                "sha256": carried(rel),
            }
        release = a.predecessor_release_id or str(
            _json(Path(self.previous["coordination_root"]) / "CURRENT_RELEASE.json")[
                "release_id"
            ]
        )
        value.update(
            cycle_id=f"refresh-{self.cutoff}-{a.name}",
            cutoff=self.cutoff,
            evaluated_on=a.evaluated_on or dt.date.today().isoformat(),
            captured_at_utc=a.captured_at or now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            refresh_started_at_utc=a.refresh_started_at,
            cutoff_owner_instruction=a.owner_instruction,
            scratch={"root_key": "world", "relative": a.name},
            predecessor={"release_id": release},
        )
        for key, rel in BUNDLES.items():
            value["public_bundles"][key] = {"root_key": "world", "relative": rel}
        self.write(f"cycle-manifest.{a.name}.json", _dump(value, sort_keys=True))


STEPS = (
    "quantbase_rollback",
    "position_closes",
    "account_financing",
    "prep_spec",
    "ledger_spec",
    "version_evidence",
    "cycle_manifest",
)


# made only after the planning pass's ledger; a --steps run that needs none of them omits them
LATE_INPUTS = ("base-dir", "targets", "p123-generation", "har-root")


def build(args: argparse.Namespace) -> list[Path]:
    cycle = Cycle(args)
    wanted = args.steps.split(",") if args.steps else list(STEPS)
    if unknown := set(wanted) - set(STEPS):
        raise PrepareError(f"no step {sorted(unknown)}")
    if not args.steps:
        for name in LATE_INPUTS:
            if getattr(args, name.replace("-", "_")) is None:
                raise PrepareError(f"--{name} is required for a full run")
    for name in STEPS:
        if name in wanted:
            getattr(cycle, name)()
    return cycle.written


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    for name, text in (
        ("previous-run", "the last committed run config"),
        ("world", "the new cycle's world folder"),
        ("evidence-root", "this refresh's capture folders"),
        ("yahoo-stage", "stage folder of the Yahoo quantbase pull"),
        ("quantbase-csv", "artifacts/csv of the new quantbase source run"),
        ("base-dir", "the cutoff's base-current bundle under <world>/in"),
        ("targets", "the cutoff's selected strategy targets csv"),
        ("fx-generation", "the new portfolio-fx-rates generation folder"),
        ("p123-generation", "the new P123 generation folder"),
        ("har-root", "the P123 har-root the generation was built from"),
    ):
        p.add_argument(
            f"--{name}", type=Path, required=name not in LATE_INPUTS, help=text
        )
    p.add_argument("--cutoff", required=True)
    p.add_argument("--steps", help="comma list of STEPS; default: all")
    p.add_argument("--name", required=True, help="cycle name, e.g. p1")
    p.add_argument("--refresh-started-at", required=True, help="first login, UTC")
    p.add_argument("--owner-instruction", required=True, help="the owner's own words")
    p.add_argument("--out", type=Path, help="write here instead of into --world")
    p.add_argument("--strategy-evidence", help="world-relative; default: previous")
    p.add_argument("--epoch-policy", help="world-relative; default: previous")
    p.add_argument("--predecessor-release-id", help="default: CURRENT_RELEASE")
    p.add_argument("--evaluated-on", help="default: today")
    p.add_argument("--captured-at", help="default: now")
    p.add_argument("--zero-financing", type=Path, help="raw history and balance pages")
    p.add_argument("--zero-financing-account", help="default: previous")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        for path in build(args):
            print(path)
    except (OSError, ValueError, KeyError) as exc:
        print(f"release-prepare-cycle: FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
