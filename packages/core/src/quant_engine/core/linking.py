"""Hard-link an identical, create-only file inside one scratch run instead of copying it."""

from __future__ import annotations

import os
from pathlib import Path
import shutil


def _long(path: str | os.PathLike[str]) -> str:
    text = os.path.abspath(path)
    if os.name == "nt" and not text.startswith("\\\\?\\"):
        return "\\\\?\\" + text
    return text


def _run_folder(path: str | os.PathLike[str]) -> Path | None:
    for parent in Path(os.path.abspath(path)).parents:
        if (parent / ".run.json").is_file():
            return parent
    return None


def _in_generation(path: str | os.PathLike[str]) -> bool:
    """Publication refuses a generation-bundle file that has a second name."""

    folder = Path(os.path.abspath(path)).parent
    return (
        bool({"generations", "candidates"} & set(folder.parts))
        or (folder / "generation.json").is_file()
    )


def link_or_copy(
    source: str | os.PathLike[str], target: str | os.PathLike[str]
) -> None:
    """``target`` gets the bytes of ``source``.

    A link only when both lie in the same scratch run folder (a governed or synced file is
    always copied, so nothing outside the run can be reached through the new name) and
    neither belongs to a generation bundle.  Use it
    only for files nothing rewrites in place.  An existing target is replaced, never written
    through."""

    long_target = _long(target)
    if os.path.lexists(long_target):
        os.unlink(long_target)
    run = _run_folder(source)
    if (
        run is not None
        and run == _run_folder(target)
        and not (_in_generation(source) or _in_generation(target))
    ):
        try:
            os.link(_long(source), long_target)
            return
        except OSError:  # no hard links here, or the link limit
            pass
    shutil.copyfile(_long(source), long_target)
