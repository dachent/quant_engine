"""What the last published release captured, and what a new capture is short of.

The list comes from the files the release actually used, never from a hand-written one:

    python tools/capture_inventory.py build <release evidence root> <inventory.json>
    python tools/capture_inventory.py check <inventory.json> <evidence root> [source_id ...]
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path

# dates and timestamps in a file name change every capture; book and fund ids do not
_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}|\d{8}(?:T[\d.]+Z?)?(?:-\d+)*")
# only files that accumulate history may be held to their old row count
_GROWS = re.compile(r"history|perf|transactions|activity|returns|nav", re.I)
_IGNORE = {"capture-manifest.json", "skipped-404.txt"}  # a tool's own log, not data
# request-hash names and statement numbers differ every run: these are held to their number, not their name
_COUNTED = re.compile(r"^(?:[0-9a-f]{64}|stmt-\d+)(\.\w+)$")


def key(name: str) -> str:
    # tools differ on zero-padding a page number: page_1 and page_0001 are one page
    return _STAMP.sub("#", re.sub(r"_page_0+(?=\d)", "_page_", name))


def inventory(source_dir: Path) -> dict[str, int]:
    """File name -> data rows of its longest CSV copy (0 for other files)."""
    found: dict[str, int] = {}
    hashed: dict[str, int] = {}
    for path in source_dir.rglob("*"):
        if not path.is_file() or path.name in _IGNORE:
            continue
        if match := _COUNTED.match(path.name):
            name = f"<counted>{match[1]}"
            hashed[name] = hashed.get(name, 0) + 1
            continue
        rows = 0
        if path.suffix.lower() == ".csv":
            rows = max(len(path.read_bytes().splitlines()) - 1, 0)
        found[key(path.name)] = max(rows, found.get(key(path.name), 0))
    return found | hashed


def shortfalls(expected: dict[str, int], source_dir: Path) -> list[tuple[str, str]]:
    """(file name, reason) for everything the last release had that this capture lacks."""
    have = inventory(source_dir) if source_dir.is_dir() else {}
    gaps = []
    for name, rows in sorted(expected.items()):
        if name not in have:
            gaps.append((name, "NOT_CAPTURED"))
        elif name.startswith("<counted>") and have[name] < rows:
            gaps.append((name, f"FEWER_FILES {rows}->{have[name]}"))
        elif _GROWS.search(name) and have[name] < rows:
            gaps.append((name, f"ROWS_SHRANK {rows}->{have[name]}"))
    return gaps


def main(argv: Sequence[str]) -> int:
    if argv[0] == "build":
        root, out = Path(argv[1]), Path(argv[2])
        doc = {d.name: inventory(d) for d in sorted(root.iterdir()) if d.is_dir()}
        out.write_text(
            json.dumps(doc, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return 0
    doc, root = json.loads(Path(argv[1]).read_text(encoding="utf-8")), Path(argv[2])
    total = 0
    for source_id in argv[3:] or sorted(doc):
        gaps = shortfalls(doc[source_id], root / source_id)
        total += len(gaps)
        print(
            f"{'FAIL' if gaps else 'PASS'} {source_id}: {len(gaps)} of {len(doc[source_id])} short"
        )
        for name, reason in gaps:
            print(f"    {name}  {reason}")
    return 1 if total else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
