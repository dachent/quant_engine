"""Flatten the release's JSON documents into analysis-ready tables (Parquet and CSV).

Every array in a document becomes a table named by its JSON path. A dict key that is data (an id,
date, mode or factor code) is not part of the name: it is a ``key1``, ``key2`` ... column, and a
record's own ``*_id`` fields are carried down to the tables nested inside it. So
``model_results.contributions`` holds the daily fit of every model, keyed by ``series_id``.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import io
import json
import re
from typing import Any

import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.csv as pa_csv  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]

_FIELD = re.compile(r"[a-z][a-z0-9_]*")
_NUMBER = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?")
_CARRIED = frozenset({"date", "mode", "surface", "partition", "evidence_mode"})
Table = dict[str, Any]  # {"rows": int, "columns": {name: [values]}}


def _scalar(value: Any) -> bool:
    return value is None or isinstance(value, (str, int, float, bool))


def _flatten(record: Mapping[str, Any], prefix: str = "") -> Iterator[tuple[str, Any]]:
    """The record's own cells; nested records stay columns, arrays of scalars become JSON."""

    for key, value in record.items():
        name = f"{prefix}{key}"
        if _scalar(value):
            yield name, value
        elif isinstance(value, dict) and all(
            _scalar(v) or isinstance(v, dict) for v in value.values()
        ):
            yield from _flatten(value, name + ".")
        elif isinstance(value, list) and all(map(_scalar, value)):
            yield name, json.dumps(value)


def tables_of(document: Any) -> dict[str, Table]:
    """JSON path (data keys removed) to its table."""

    tables: dict[str, Table] = {}

    def add(path: str, row: Mapping[str, Any]) -> None:
        table = tables.setdefault(path or "root", {"rows": 0, "columns": {}})
        columns, count = table["columns"], table["rows"]
        for name, value in row.items():
            if name not in columns:  # not setdefault: its list is built every call
                columns[name] = [None] * count
            columns[name].append(value)
        table["rows"] = count + 1
        for column in columns.values():
            if len(column) == count:
                column.append(None)

    def keyed(context: Mapping[str, Any], key: str) -> dict[str, Any]:
        depth = 1 + sum(name.startswith("key") for name in context)
        return {**context, f"key{depth}": key}

    def walk(value: Any, path: str, context: Mapping[str, Any]) -> None:
        if isinstance(value, dict):
            data_keys = [k for k in value if not _FIELD.fullmatch(k)]
            if (
                value
                and len(data_keys) == len(value)
                and all(map(_scalar, value.values()))
            ):
                for key, item in value.items():
                    add(path, {**keyed(context, key), "value": item})
                return
            for key, item in value.items():
                if _scalar(item):
                    continue
                if _FIELD.fullmatch(key):
                    walk(item, f"{path}.{key}" if path else key, context)
                else:
                    walk(item, path, keyed(context, key))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    row = {**context, **dict(_flatten(item))}
                    add(path, row)
                    inherited = {
                        **context,
                        **{
                            k: v
                            for k, v in item.items()
                            if _scalar(v) and (k.endswith("_id") or k in _CARRIED)
                        },
                    }
                    for key, child in item.items():
                        nested = isinstance(child, dict) or (
                            isinstance(child, list) and not all(map(_scalar, child))
                        )
                        if nested:
                            walk(child, f"{path}.{key}", inherited)
                elif isinstance(item, list) and all(map(_scalar, item)):
                    add(path, {**context, **{f"c{i}": v for i, v in enumerate(item)}})
                elif isinstance(item, list):
                    walk(item, path, {**context, "outer_index": index})
                else:
                    add(path, {**context, "index": index, "value": item})

    walk(document, "", {})
    return tables


def _array(name: str, values: list[Any]) -> pa.Array:
    present = [v for v in values if v is not None]
    kinds = {type(v) for v in present}
    identifier = name.endswith(
        ("_id", "_sha256", "identity", "symbol")
    ) or name.startswith("key")
    if kinds == {str} and not identifier and all(map(_NUMBER.fullmatch, present)):
        # Money and returns are published as decimal strings; the JSON keeps them exactly.
        return pa.array([None if v is None else float(v) for v in values], pa.float64())
    if kinds <= {bool} and kinds:
        return pa.array(values, pa.bool_())
    if kinds == {int} and all(-(2**63) <= v < 2**63 for v in present):
        return pa.array(values, pa.int64())
    if kinds and kinds <= {int, float}:
        return pa.array([None if v is None else float(v) for v in values], pa.float64())
    return pa.array([None if v is None else str(v) for v in values], pa.string())


def encode(table: Table) -> tuple[bytes, bytes, list[tuple[str, str]]]:
    """(parquet, csv, [(column, type)]) of one table."""

    arrow = pa.table(
        {name: _array(name, values) for name, values in table["columns"].items()}
    )
    parquet, text = io.BytesIO(), io.BytesIO()
    pq.write_table(arrow, parquet, compression="zstd")
    pa_csv.write_csv(arrow, text)
    return (
        parquet.getvalue(),
        text.getvalue(),
        [(field.name, str(field.type)) for field in arrow.schema],
    )
