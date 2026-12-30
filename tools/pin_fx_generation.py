"""Move the financial contract to this cycle's FX generation. No approval: the source is what was approved.

Refused unless the new file repeats every rate of the pinned one and reaches the cutoff.

    python tools/pin_fx_generation.py <pinned generation dir> <new generation dir> <cutoff>
"""

from __future__ import annotations

import csv
import hashlib
import json
import sys
from collections.abc import Sequence
from pathlib import Path

try:  # run as a script or imported as ``tools.pin_fx_generation``
    import portfolio_financial_mvp_contract as mvp
except ImportError:  # pragma: no cover
    from tools import portfolio_financial_mvp_contract as mvp

REPO = Path(__file__).resolve().parents[1]
CONTRACT = "contracts/portfolio-financial-mvp-source-v1.json"
BINDS_THE_CONTRACT = (  # these record the contract's own hashes
    "contracts/portfolio-hwm-policy-v4.json",
    "tests/core/test_portfolio_financial_mvp_contract.py",
)


def _read(generation: Path) -> tuple[dict[tuple[str, str], str], dict[str, str], dict]:
    with (generation / "rates.csv").open(encoding="utf-8", newline="") as stream:
        rates = {(r["date"], r["currency"]): r["rate"] for r in csv.DictReader(stream)}
    ids = {"generation": generation.name}
    for name in ("generation.json", "catalog.json", "rates.csv"):
        ids[name] = hashlib.sha256((generation / name).read_bytes()).hexdigest()
    return (
        rates,
        ids,
        json.loads((generation / "catalog.json").read_text(encoding="utf-8")),
    )


def repin(old: Path, new: Path, cutoff: str, text: str) -> str:
    old_rates, old_ids, old_catalog = _read(old)
    new_rates, new_ids, catalog = _read(new)
    changed = sorted(k for k, v in old_rates.items() if new_rates.get(k) != v)
    if changed:
        raise SystemExit(
            f"STOP FX_HISTORY_CHANGED: {len(changed)} rate(s), first {changed[0]}"
        )
    coverage = catalog["coverage"]
    if coverage["observed_end"] < cutoff or coverage["known_gaps"]:
        raise SystemExit(f"STOP FX_SHORT_OR_GAPPED: ends {coverage['observed_end']}")
    if old_ids["generation"] not in text:
        raise SystemExit(
            "STOP FX_PIN_NOT_FOUND: the first argument is not the pinned generation"
        )
    for key, value in old_ids.items():
        text = text.replace(value, new_ids[key])
    ends = (old_catalog["coverage"]["observed_end"], coverage["observed_end"])
    # only inside the FX source block: other sources carry the same dates
    at = text.find(f'"generation_id": "{new_ids["generation"]}"')
    if at >= 0:
        head = text.rfind('"source_version": "portfolio-fx-rates:', 0, at)
        tail = text.find("}", at)
        block = text[head:tail].replace(f'"{ends[0]}"', f'"{ends[1]}"')
        text = text[:head] + block + text[tail:]
    return text


def main(argv: Sequence[str]) -> int:
    old, new, cutoff = Path(argv[0]), Path(argv[1]), argv[2]
    path = REPO / CONTRACT

    def hashes() -> tuple[str, str]:
        raw = path.read_bytes()
        return hashlib.sha256(raw).hexdigest(), mvp.contract_digest(json.loads(raw))

    before = hashes()
    path.write_bytes(
        repin(old, new, cutoff, path.read_bytes().decode("utf-8")).encode("utf-8")
    )
    after = hashes()
    for name in BINDS_THE_CONTRACT:
        text = (REPO / name).read_bytes()
        for was, now in zip(before, after, strict=True):
            text = text.replace(was.encode(), now.encode())
        (REPO / name).write_bytes(text)
    mvp.main(["generate", "--output-root", str(REPO / "generated" / "financial-mvp")])
    print(f"pinned FX generation {new.name[:12]} through {cutoff}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
