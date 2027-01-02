"""The browser's copy of the panel data: the published payload minus fields the page never names.

``data/dashboard_data.json`` stays complete (validators, QA and the export zip read it). Only
``data/dashboard_data.js``, which the page loads, drops them. A field is dropped when its name
appears nowhere in ``app.js``; displaying it later keeps it again without editing a list.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
import re
from typing import Any

# Blocks whose rows carry provenance the page does not render. Other blocks are left alone.
BLOCKS = (
    "account_manifest",
    "decomposition_lenses",
    "factor_analysis",
    "invested_capital",
    "leverage_disclosures",
    "weekly_returns",
)
# Only field-like names: ids ("p123-eu"), dates and factor codes ("MKT_RF") are data, not fields.
_FIELD = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def export_name(cutoff: str, report_sha256: str) -> str:
    """The export zip's file name; the panel links to it before the zip exists."""

    return f"qe-export-{cutoff}-{report_sha256[:12]}.zip"


def unshown_keys(data: Mapping[str, Any], app_js: str) -> list[str]:
    """Field names in the blocks that ``app.js`` never mentions."""

    words = set(_WORD.findall(app_js))
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key not in words and _FIELD.fullmatch(key):
                    found.add(key)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for block in BLOCKS:
        walk(data.get(block))
    return sorted(found)


def drop_keys(data: Mapping[str, Any], keys: Collection[str]) -> dict[str, Any]:
    """``data`` without those fields inside ``BLOCKS``; everything else is the same object."""

    dropped = frozenset(keys)

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items() if k not in dropped}
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return {k: walk(v) if k in BLOCKS else v for k, v in data.items()}
