"""Compare every value of a rebuilt release with a published one.

    python tools/release_compare.py --published <data root> --published-release <id> \
        --candidate <root> [--candidate <root>] --candidate-release <id> --out report.json

Reads only.  The differences that are allowed are written in contracts/release-compare-allowed-v1.json;
any other difference is listed and the exit code is 1.
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from fnmatch import fnmatch
import json
from pathlib import Path
import re
from typing import Any

from quant_engine.core import check_entry_interpreter

from portfolio_pipeline_materialize import PRODUCTION_ROOTS, PROVIDER_ROOTS

ALLOWED = (
    Path(__file__).resolve().parents[1] / "contracts/release-compare-allowed-v1.json"
)
TEXT = {".json", ".jsonl", ".csv", ".html", ".js", ".css", ".md", ".txt", ".xml"}


class Rules:
    def __init__(self, value: dict[str, Any]) -> None:
        self.mask = [re.compile(r["pattern"]) for r in value["mask"]]
        self.keys = [re.compile(r["key"]) for r in value["ignore_keys"]]
        self.unordered = [re.compile(r["path"]) for r in value["unordered_lists"]]
        self.files = [r["glob"] for r in value["ignore_files"]]

    def text(self, value: str) -> str:
        for pattern in self.mask:
            value = pattern.sub("#", value)
        return value

    def plain(self, value: Any, path: str = "") -> Any:
        """The value with every allowed difference taken out."""

        if isinstance(value, dict):
            found: dict[str, list[Any]] = {}
            for k, v in value.items():
                if not any(p.search(k) for p in self.keys):
                    found.setdefault(self.text(k), []).append(
                        self.plain(v, f"{path}.{k}")
                    )
            return {  # keys that are ids mask to one name: keep every value
                k: v[0]
                if len(v) == 1
                else sorted(v, key=lambda x: json.dumps(x, sort_keys=True, default=str))
                for k, v in found.items()
            }
        if isinstance(value, list):
            items = [self.plain(v, path) for v in value]
            if any(p.search(path) for p in self.unordered):
                items.sort(key=lambda v: json.dumps(v, sort_keys=True, default=str))
            return items
        return self.text(value) if isinstance(value, str) else value


def differences(old: Any, new: Any, path: str = "$") -> list[str]:
    if isinstance(old, dict) and isinstance(new, dict):
        found = [f"{path}.{k}: only published" for k in old.keys() - new.keys()]
        found += [f"{path}.{k}: only rebuilt" for k in new.keys() - old.keys()]
        for key in sorted(old.keys() & new.keys()):
            found += differences(old[key], new[key], f"{path}.{key}")
        return found
    if isinstance(old, list) and isinstance(new, list):
        if len(old) != len(new):
            return [f"{path}: {len(old)} items published, {len(new)} rebuilt"]
        return [
            d
            for i, pair in enumerate(zip(old, new))
            for d in differences(*pair, f"{path}[{i}]")
        ]
    if old == new or (old != old and new != new):  # NaN
        return []
    return [f"{path}: {str(old)[:120]!r} -> {str(new)[:120]!r}"]


def load(path: Path, rules: Rules) -> Any:
    if path.suffix == ".parquet":
        import pyarrow.parquet as parquet  # type: ignore[import-untyped]

        return rules.plain(parquet.read_table(path).to_pylist())
    if path.suffix == ".json":
        return rules.plain(json.loads(path.read_bytes().decode("utf-8-sig")))
    if path.suffix in TEXT:
        return rules.text(path.read_bytes().decode("utf-8-sig")).splitlines()
    return path.read_bytes()


def files_of(folder: Path, rules: Rules) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file():
            name = p.relative_to(folder).as_posix()
            masked = rules.text(name)
            found[name if masked in found else masked] = p
    return found


def compare_tree(old: Path, new: Path, rules: Rules) -> dict[str, Any]:
    left, right = files_of(old, rules), files_of(new, rules)
    result: dict[str, Any] = {
        "files": len(left),
        "identical": 0,
        "allowed": 0,
        "ignored": 0,
        "unexplained": {n: ["only published"] for n in left.keys() - right.keys()}
        | {n: ["only rebuilt"] for n in right.keys() - left.keys()},
    }
    for name in sorted(left.keys() & right.keys()):
        if left[name].read_bytes() == right[name].read_bytes():
            result["identical"] += 1
        elif any(fnmatch(name, g) for g in rules.files):
            result["ignored"] += 1
        else:
            found = differences(load(left[name], rules), load(right[name], rules))
            if found:
                result["unexplained"][name] = [
                    f"{len(found)} difference(s)",
                    *found[:8],
                ]
            else:
                result["allowed"] += 1
    return result


def generation(bases: Sequence[Path], root_id: str, generation_id: str) -> Path:
    if root_id in PROVIDER_ROOTS:
        relative = Path(PROVIDER_ROOTS[root_id])
    else:
        relative = Path("dataPortfolio") / PRODUCTION_ROOTS[root_id]
    for base in bases:
        folder = base / relative / "generations" / generation_id
        if folder.is_dir():
            return folder
    raise FileNotFoundError(f"{root_id} generation {generation_id} under {bases}")


def manifest(bases: Sequence[Path], release_id: str) -> dict[str, str]:
    for base in bases:
        path = base / "dataPortfolio/releases-refresh-2026/releases" / release_id
        if (path / "release.json").is_file():
            value = json.loads((path / "release.json").read_bytes())
            return {t["root_id"]: t["proposed_generation_id"] for t in value["targets"]}
    raise FileNotFoundError(f"release {release_id} under {bases}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--published", type=Path, action="append", required=True)
    parser.add_argument("--published-release", required=True)
    parser.add_argument("--candidate", type=Path, action="append", required=True)
    parser.add_argument("--candidate-release", required=True)
    parser.add_argument("--allowed", type=Path, default=ALLOWED)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if (
        code := check_entry_interpreter("release compare", "release-compare")
    ) is not None:
        return code
    rules = Rules(json.loads(args.allowed.read_bytes()))
    old = manifest(args.published, args.published_release)
    new = manifest(args.candidate, args.candidate_release)
    roots: dict[str, Any] = {
        r: {"unexplained": {"release": ["root in one release only"]}}
        for r in old.keys() ^ new.keys()
    }
    for root_id in sorted(old.keys() & new.keys()):
        roots[root_id] = compare_tree(
            generation(args.published, root_id, old[root_id]),
            generation(args.candidate, root_id, new[root_id]),
            rules,
        )
    bad = sum(len(r["unexplained"]) for r in roots.values())
    with args.out.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump({"unexplained_files": bad, "roots": roots}, handle, indent=1)
    totals = {
        k: sum(r.get(k, 0) for r in roots.values())
        for k in ("files", "identical", "allowed", "ignored")
    }
    print(f"release-compare: {totals} unexplained_files={bad}")
    for root_id, result in roots.items():
        for name, found in list(result["unexplained"].items())[:5]:
            print(f"  {root_id}/{name}: {found[:2]}")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
