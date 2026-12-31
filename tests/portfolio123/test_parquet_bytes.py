"""A rebuilt table with unchanged content keeps the previous generation's bytes."""

from __future__ import annotations

from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from quant_engine.portfolio123.generation import _write_parquet


def test_equal_content_keeps_the_prior_bytes(tmp_path: Path) -> None:
    prior = tmp_path / "prior.parquet"
    pq.write_table(pa.table({"a": pa.array(["1"])}), prior, compression="zstd")
    same = _write_parquet([{"a": "1"}], tmp_path / "same.parquet", prior)
    assert (tmp_path / "same.parquet").read_bytes() == prior.read_bytes()
    assert same[2] == 1
    _write_parquet([{"a": "2"}], tmp_path / "new.parquet", prior)
    assert pq.read_table(tmp_path / "new.parquet")["a"].to_pylist() == ["2"]
