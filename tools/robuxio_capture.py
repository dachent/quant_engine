"""Save Robuxio's published benchmark series (public, no login) exactly as served.

    python tools/robuxio_capture.py --out-dir <evidence root>/robuxio_track_record/<run>

Records only; ``capture_refresh.py --record`` checks it (every calendar day, up to the cutoff).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
import urllib.request

URL = "https://robuxio-benchmark-api-production.up.railway.app/api/benchmarks/robuxio?period=all"
NAME = "api_benchmarks_robuxio__period-all.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", required=True, type=Path)
    out = parser.parse_args(argv).out_dir
    if out.exists():
        print("refused: out-dir already exists", file=sys.stderr)
        return 2
    request = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read()
    out.mkdir(parents=True)
    (out / NAME).write_bytes(body)
    print(f"saved {len(body)} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
