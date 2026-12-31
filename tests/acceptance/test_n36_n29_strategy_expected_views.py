"""N36/B7 and N29: two oracle metrics whose strategy-level views the validator never read.

On the smoke9 generation (panel 07fe4351, report a839e452) three critical oracle rows
were NOT_READY with "metric has no production view" although the producer was right:

* ``invested_capital.strategy.cutoff`` for robuxio-crypto (39307.71895851947865097816
  against the oracle's 39307.72002, tolerance 0.01) and volatis-strategy (39310): the
  validator had no ``resolve_metric`` branch for the metric, so nothing compared them;
* ``mwr.strategy`` for tt-portfolio (the recomputed XIRR against the oracle value,
  tolerance 1e-8): the strategy-level MWR recompute declined because two
  ``BLOCKED_ADMISSION`` epoch rows (no cash flows) were not skipped, although the
  oracle leaves the same assignment-only epochs out (R2).

The rows below are synthetic stand-ins with the smoke9 shape in
``rows/smoke9_real_rows.json`` (issue 696); the oracle rows keep the v11 row shapes.  A comparison that agrees is asserted positively (the view or the recomputed
value is read back), not by the absence of a finding.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


FIXTURE = Path(__file__).parent / "rows" / "smoke9_real_rows.json"


TT_BLOCKED_START = "2025-11-25"
TT_BLOCKED_END = "2026-01-04"


def _real() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text(encoding="ascii"))


# ---------------------------------------------------------------- N36 / B7: resolver


# ------------------------------------------- N29: strategy MWR beside blocked epochs


def test_n29_the_blocked_window_constants_match_the_real_rows() -> None:
    """The fixture's blocked tuple is the one the census rows above name."""

    blocked = [
        row
        for row in _real()["tt_twr_mwr"]
        if row["epoch_output_status"] == "BLOCKED_ADMISSION"
    ]
    assert {(r["effective_start"], r["effective_end"]) for r in blocked} == {
        (TT_BLOCKED_START, TT_BLOCKED_END)
    }
