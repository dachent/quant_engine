"""SYNTHETIC captures: one recorded run per source that holds every item the real contract declares, no provider data."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any


def write_captures(
    cp: Any,  # the capture_pipeline module under the name the caller imported it by
    root: Path,
    sources: Mapping[str, Any],
    day: str,
    *,
    skip: Collection[str] = (),
) -> Path:
    """``skip`` names items to leave out."""

    for sid, source in sources.items():
        run = root / sid / "run1"
        for item in source.items:
            if item.item_id in skip:
                continue
            path = run / "raw" / item.file.replace("*", "x")
            path.parent.mkdir(parents=True, exist_ok=True)
            end = min(item.ends_on or day, day)
            field = item.field or "note"
            text = {
                ".csv": f"{field}\n{end}\n",
                ".json": f'{{"{field}": "{end}"}}',
                ".xml": f'<r {field}="{end.replace("-", "")}"/>',
            }.get(path.suffix, f"{field}: {end}\n")
            path.write_text(text, encoding="utf-8")
        if run.is_dir():
            cp.hash_files(
                run,
                run / cp.MANIFEST_NAME,
                source_id=sid,
                captured_on=day,
                tool="synthetic",
            )
    return root
