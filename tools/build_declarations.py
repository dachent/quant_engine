"""Every hand-kept declaration a release build reads, and whether each one still reaches the cutoff.

A declaration is a file a person writes, not one a stage produces: admit windows, allocation snapshots, crosswalks,
policies. Nothing upstream notices when one is carried forward, and moving only its ``as_of_date`` hides it. This check
reads the windows and snapshots themselves.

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

ROOT = Path(__file__).resolve().parents[1]
# A statement account is valued at its last statement; quarterly ones are the longest (capture contract, John Hancock).
STATEMENT_MAX_AGE_DAYS = 100
INPUTS = "ops/mvp2-release/inputs"


class DeclarationError(ValueError):
    """The declaration cannot be found or judged."""


# (end that was judged, reason it is stale or "")
Judge = Callable[[bytes, date], tuple[str, str]]


def _dated(dotted: str) -> Judge:
    def judge(raw: bytes, cutoff: date) -> tuple[str, str]:
        value = json.loads(raw)
        for part in dotted.split("."):
            value = value[part]
        end = date.fromisoformat(value)
        return value, f"{dotted} ends before the cutoff" if end < cutoff else ""

    return judge


def _reserve_windows(raw: bytes, cutoff: date) -> tuple[str, str]:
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


def _dependence_snapshot(raw: bytes, cutoff: date) -> tuple[str, str]:
    """The pinned allocation snapshot is current only for a build that weights the stress by it. The builder that takes
    current capital at the cutoff does not, and the snapshot cannot be repinned before that cutoff's baseline exists."""

    end, stale = _dated("allocation_authority.as_of_date")(raw, cutoff)
    builder = ROOT / "tools" / "portfolio_current_dependence.py"
    if "def _current_weights(" in builder.read_text(encoding="utf-8"):
        return end, ""
    return end, stale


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
    Declaration("cycle", "epoch_admission_policy", _dated("as_of_date")),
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
        f"{INPUTS}/current-epoch-crosswalk.json",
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
        _dated("as_of_date"),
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
        root = config.get("release_inputs_root")
        return None if root is None else Path(root) / item.key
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
                    end, stale = item.judge(raw, cut)
                    status, detail = ("STALE", stale) if stale else ("OK", item.note)
        except (OSError, ValueError, KeyError, TypeError) as exc:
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
