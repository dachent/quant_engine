"""Every hand-kept declaration a release build reads, and whether each one still reaches the cutoff.

A declaration is a file a person writes, not one a stage produces: admit windows, allocation snapshots, crosswalks,
policies. Nothing upstream notices when one is carried forward, and moving only its ``as_of_date`` hides it. This check
reads the windows and snapshots themselves, and compares a declaration with the records it must agree with where it can.

    python tools/build_declarations.py --config <run.json>     # table; exit 1 when one is stale or unreadable

``STALE`` and ``UNREADABLE`` refuse. ``LISTED`` names a declaration that has no end to judge, or whose end another check
owns, with the reason. ``NOT_CONFIGURED`` is an optional input this run does not name.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
import json
from pathlib import Path
import sys
from typing import Any

import account_financing
import nested_strategy_tag_map
from quant_engine.core import resolve_release_input
import release_cycle_manifest

ROOT = Path(__file__).resolve().parents[1]
# A statement account is valued at its last statement; quarterly ones are the longest (capture contract, John Hancock).
STATEMENT_MAX_AGE_DAYS = 100
INPUTS = "ops/mvp2-release/inputs"


class DeclarationError(ValueError):
    """The declaration cannot be found or judged."""


# (declaration bytes, cutoff, run config) -> (end that was judged, reason it is stale or "")
Judge = Callable[[bytes, date, Mapping[str, Any]], tuple[str, str]]


def _dated(dotted: str) -> Judge:
    def judge(raw: bytes, cutoff: date, _config: Mapping[str, Any]) -> tuple[str, str]:
        value = json.loads(raw)
        for part in dotted.split("."):
            value = value[part]
        end = date.fromisoformat(value)
        return value, f"{dotted} ends before the cutoff" if end < cutoff else ""

    return judge


def _reserve_windows(
    raw: bytes, cutoff: date, _config: Mapping[str, Any]
) -> tuple[str, str]:
    """Each account's newest admit window reaches the cutoff; ``as_of_date`` is not evidence of that."""

    ends, stale = [], []
    for alias, role in account_financing.load_sleeve_roles(raw).items():
        if role.nav_authority == "NONE":
            continue
        # an open window has no end to miss
        end = max((w[1] or "9999-12-31" for w in role.admit_windows), default="")
        need = cutoff
        if role.nav_authority == "STATEMENT":
            need -= timedelta(days=STATEMENT_MAX_AGE_DAYS)
        ends.append(end)
        if end < need.isoformat():
            stale.append(f"{alias} admit window ends {end or 'nowhere'}")
    if not ends:
        raise DeclarationError("no sleeve role with admit windows")
    return min(ends), "; ".join(stale)


def _dependence_snapshot(
    raw: bytes, cutoff: date, config: Mapping[str, Any]
) -> tuple[str, str]:
    """The pinned allocation snapshot is current only for a build that weights the stress by it. The builder that takes
    current capital at the cutoff does not, and the snapshot cannot be repinned before that cutoff's baseline exists."""

    end, stale = _dated("allocation_authority.as_of_date")(raw, cutoff, config)
    builder = ROOT / "tools" / "portfolio_current_dependence.py"
    if "def _current_weights(" in builder.read_text(encoding="utf-8"):
        return end, ""
    return end, stale


CROSSWALK = "current-epoch-crosswalk.json"


def _release_input(config: Mapping[str, Any], relative: str) -> Path | None:
    """The file in the run's pinned release-inputs root, digest-verified; None when the run names no root."""

    root = config.get("release_inputs_root")
    if root is None:
        return None
    pin = config["release_inputs_manifest_sha256"]
    return resolve_release_input(ROOT, relative, root=root, manifest_sha256=pin)


def _epoch_admissions(
    raw: bytes, cutoff: date, config: Mapping[str, Any]
) -> tuple[str, str]:
    """The admitted epochs are exactly the crosswalk's included ones, so the policy is as current as the crosswalk. Its
    own ``as_of_date`` is not read: it says when the policy was written."""

    source = _release_input(config, f"{INPUTS}/{CROSSWALK}") or (
        ROOT / "contracts" / f"account-strategy-{CROSSWALK[:-5]}-v1.json"
    )
    crosswalk = source.read_bytes()
    end, stale = _dated("calculation_cutoff_date")(crosswalk, cutoff, config)
    if stale:
        return end, f"crosswalk {stale}"

    def epochs(rows: list[dict[str, Any]]) -> set[tuple[str, str, str, str]]:
        return {
            (
                row["account_id"],
                row["strategy_id"],
                row["effective_start"],
                row["effective_end"] or "open",
            )
            for row in rows
        }

    admitted = epochs(
        [r for r in json.loads(raw)["admissions"] if r["status"] == "FUNDED"]
    )
    current = epochs(
        [
            r
            for r in json.loads(crosswalk)["rows"]
            if r["product_epoch_disposition"] == "INCLUDED_PRODUCT_EPOCH"
        ]
    )
    if not current:
        raise DeclarationError("the crosswalk includes no epoch")
    differs = [
        f"{side} {' '.join(epoch)}"
        for side, only in (
            ("only in the policy:", admitted - current),
            ("only in the crosswalk:", current - admitted),
        )
        for epoch in sorted(only)
    ]
    return end, "; ".join(differs)


def _order_references(
    raw: bytes, cutoff: date, config: Mapping[str, Any]
) -> tuple[str, str]:
    """Every order reference after the map's date, up to the cutoff, belongs to a sleeve that was open that day, in the
    provider generation this cycle reads. That generation must itself reach the cutoff."""

    tag_map = nested_strategy_tag_map.validate_tag_map(raw)
    manifest = json.loads(Path(config["cycle_manifest"]).read_text(encoding="utf-8"))
    roots = release_cycle_manifest.parse_roots([], Path(config["cycle_roots_file"]))
    unmatched: dict[str, str] = {}
    for parent in tag_map.parents:
        # the fund map (fund_id) is judged by build_quantbase_fund_facts, which refuses a fund nobody declared
        if parent.tag_field != "orderReference":
            continue
        provider = parent.provider_id
        generation = release_cycle_manifest.provider_generation(
            provider,
            manifest["providers"][provider],
            roots,
            cutoff.isoformat(),
            manifest["evaluated_on"],
        )
        catalog = json.loads(
            (
                Path(generation["generation_dir"]) / f"{provider}-catalog.json"
            ).read_bytes()
        )
        account = parent.parent_account_id
        if account not in {a["account_id"] for a in catalog["accounts"]}:
            raise DeclarationError(f"the catalog lacks the map's account {account}")
        later = [
            (date.fromisoformat(row["event_date"]), row.get("order_reference"))
            for row in catalog["transactions"]
            if row["account_id"] == account and row["kind"].startswith("TRADE:")
        ]
        later = [(d, ref) for d, ref in later if tag_map.as_of_date < d <= cutoff]
        if later and not any(ref for _, ref in later):
            raise DeclarationError("no trade after the map's date carries a reference")
        for day, reference in later:
            if reference and parent.resolve(reference, day) is None:
                unmatched.setdefault(parent.normalize(reference), day.isoformat())
    return cutoff.isoformat(), "; ".join(
        f"order reference {reference} on {day} matches no open sleeve"
        for reference, day in sorted(unmatched.items())
    )


@dataclass(frozen=True)
class Declaration:
    where: str  # config: run-config key; repo: this checkout; inputs: release-inputs root; cycle: cycle-manifest key
    key: str
    judge: Judge | None  # None: listed, never refused
    note: str = ""
    optional: bool = False


DECLARATIONS: tuple[Declaration, ...] = (
    Declaration("config", "account_roles", _reserve_windows),
    Declaration("config", "account_financing", _reserve_windows, optional=True),
    Declaration("config", "quantbase_rollback", _dated("cutoff"), optional=True),
    Declaration("cycle", "epoch_admission_policy", _epoch_admissions),
    Declaration(
        "repo",
        "contracts/portfolio-dependence-policy-v1.json",
        _dependence_snapshot,
        "allocation snapshot; the build weights by current capital instead",
    ),
    Declaration(
        "repo",
        "contracts/account-strategy-current-epoch-crosswalk-v1.json",
        _dated("calculation_cutoff_date"),
    ),
    Declaration(
        "inputs",
        f"{INPUTS}/{CROSSWALK}",
        _dated("calculation_cutoff_date"),
    ),
    Declaration(
        "inputs", f"{INPUTS}/baseline/baseline-declared-inputs.json", _dated("cutoff")
    ),
    Declaration(
        "inputs", f"{INPUTS}/seeds/attribution-spec-template.json", _dated("as_of_date")
    ),
    Declaration(
        "inputs",
        f"{INPUTS}/sleeves/sleeve-declared-inputs.json",
        _dated("window.last_day"),
    ),
    Declaration(
        "inputs",
        f"{INPUTS}/sleeves/quantbase/declared-inputs.json",
        _dated("data_cutoff"),
    ),
    Declaration(
        "inputs",
        f"{INPUTS}/sleeves/nested-strategy-tag-map.json",
        _order_references,
        "trades without an order reference follow the map's own unmatched rule",
    ),
    *(
        Declaration("inputs", f"{INPUTS}/sleeves/{name}.json", None, "carries no date")
        for name in (
            "disclosure-inputs",
            "sleeve-policy-manifest",
            "strategy-basis-declaration",
        )
    ),
    Declaration(
        "config",
        "statement_reserves",
        None,
        "pins statement generations; their windows are judged in account_roles",
        optional=True,
    ),
    Declaration(
        "config",
        "calendar_authority",
        None,
        "written after this run's first attempt, so it cannot be judged before the run",
        optional=True,
    ),
    Declaration(
        "repo",
        "contracts/portfolio-financial-mvp-source-v1.json",
        None,
        "census of open assignments, changed only with an owner decision",
    ),
    Declaration(
        "repo",
        "contracts/portfolio-hwm-owner-acceptance-v1.json",
        None,
        "accepts a proof the build makes; a newer proof reads PENDING_OWNER_ACCEPTANCE",
    ),
    *(
        Declaration("repo", f"contracts/{name}.json", None, "its date is authorship")
        for name in (
            "account-strategy-flow-classification-policy-v1",
            "portfolio-control-panel-source-v1",
            "portfolio-decision-policy-v1",
            "portfolio-economic-driver-clusters-v1",
            "portfolio-hwm-gap-bounds-v1",
            "portfolio-hwm-policy-v4",
            "portfolio-known-issues-v1",
            "portfolio-performance-policy-v1",
            "portfolio-strategy-underwriting-v1",
        )
    ),
)


def _under_root(config: Mapping[str, Any], key: str, relative: str) -> Path:
    roots = json.loads(Path(config["cycle_roots_file"]).read_text(encoding="utf-8"))
    return Path(roots[key]) / relative


def _locate(item: Declaration, config: Mapping[str, Any]) -> Path | None:
    """The file this run reads, or None when the run does not name it."""

    if item.where == "repo":
        return ROOT / item.key
    if item.where == "inputs":
        # g0's inputs:release-inputs row judges a missing root
        return _release_input(config, item.key)
    if item.where == "cycle":
        manifest = json.loads(
            Path(config["cycle_manifest"]).read_text(encoding="utf-8")
        )
        located = manifest[item.key]["path"]
        return _under_root(config, located["root_key"], located["relative"])
    value = config.get(item.key)
    if value is None:
        if item.optional:
            return None
        raise DeclarationError(f"run config lacks {item.key!r}")
    # an absolute path, or ROOT_KEY:relative@sha256 (a drive letter is one character)
    key, colon, rest = str(value).partition(":")
    if colon and len(key) > 1:
        return _under_root(config, key, rest.partition("@")[0])
    return Path(value)


def check(config: Mapping[str, Any], cutoff: str) -> list[dict[str, str]]:
    """One row per declaration: name, status, end, detail."""

    cut = date.fromisoformat(cutoff)
    rows = []
    for item in DECLARATIONS:
        status, end, detail = "LISTED", "", item.note
        try:
            path = _locate(item, config)
            if path is None:
                status, detail = "NOT_CONFIGURED", ""
            else:
                raw = path.read_bytes()
                if item.judge is not None:
                    end, stale = item.judge(raw, cut, config)
                    status, detail = ("STALE", stale) if stale else ("OK", item.note)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            release_cycle_manifest.CycleManifestError,
        ) as exc:
            status, detail = "UNREADABLE", f"{type(exc).__name__}: {exc}"
        rows.append({"name": item.key, "status": status, "end": end, "detail": detail})
    return rows


def refused(rows: list[dict[str, str]]) -> list[dict[str, str]]:
    return [r for r in rows if r["status"] in ("STALE", "UNREADABLE")]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)
    config = json.loads(args.config.read_text(encoding="utf-8"))
    rows = check(config, config["requested_as_of"])
    for row in rows:
        print(
            f"{row['status']:14} {row['end']:10} {row['name']}  {row['detail']}".rstrip()
        )
    return 1 if refused(rows) else 0


if __name__ == "__main__":
    sys.exit(main())
