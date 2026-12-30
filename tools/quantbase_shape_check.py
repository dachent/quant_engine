"""Before a Quantbase capture: does the site still send what the converter reads? No override.

Opens one fund page in the signed-in browser (read-only) and exits 1 when a field is missing or empty.

    python tools/quantbase_shape_check.py --cdp-url http://127.0.0.1:9334
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from typing import Any
from urllib.parse import quote

# pageProps the converter turns into the fund price and stats files
REQUIRED = ("fundPriceData", "fundStatsData")
PROBE_FUND = "Crisis Factor Investing"


def problems(payloads: Sequence[Any]) -> list[str]:
    """A field is good when at least one payload of the page load carries it non-empty."""
    seen: dict[str, bool] = {}
    for body in payloads:
        if not isinstance(body, dict):
            continue
        props = (
            body.get("pageProps") or (body.get("props") or {}).get("pageProps") or {}
        )
        for field in REQUIRED:
            if field in props:
                seen[field] = seen.get(field, False) or bool(props[field])
    return [
        f"{field}: {'EMPTY' if field in seen else 'GONE'}"
        for field in REQUIRED
        if not seen.get(field)
    ]


def page_payloads(cdp_url: str) -> list[Any]:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        page = pw.chromium.connect_over_cdp(cdp_url).contexts[0].new_page()
        responses: list[Any] = []
        page.on("response", lambda r: responses.append(r))
        page.goto(
            "https://app.getquantbase.com/fund/details/" + quote(PROBE_FUND),
            timeout=60000,
        )
        page.wait_for_timeout(15000)
        payloads = [
            json.loads(
                page.evaluate(
                    "() => document.getElementById('__NEXT_DATA__').textContent"
                )
            )
        ]
        for response in responses:
            if "/_next/data/" in response.url:
                try:
                    payloads.append(response.json())
                except Exception:  # noqa: BLE001 - a body the browser no longer holds
                    continue
        page.close()
    return payloads


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cdp-url", required=True)
    found = problems(page_payloads(parser.parse_args(argv).cdp_url))
    if found:
        print("STOP QUANTBASE_SHAPE_CHANGED: " + "; ".join(found))
        print(
            "Do not capture. Update the converter and this list from what the site sends now."
        )
        return 1
    print("PASS: the site sends every field the converter reads")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
