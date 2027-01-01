"""Turn the recorder's Quantbase recordings into the converter's CSVs, with no hand-written manifest.

    python tools/quantbase_intake_manifest.py --recording <run root> [--recording ...] --cutoff <D> \
        --reference owner-instruction:<today> --work <private dir> --out <dir>

Writes the intake manifest from the recordings themselves, then stage, parse, verify and convert.
The recording holds the login token: ``--work`` must be a local folder and nothing from it is printed.
"""

from __future__ import annotations

import argparse
import base64
import collections
from collections.abc import Sequence
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import sys
from typing import Any
from urllib.parse import urlsplit

import capture_quantbase_har as intake
import quantbase_har_to_csv as converter
from quant_engine.web_contracts import QUANTBASE_CONTRACT

# what every release so far has read; a recording without them did not reach those pages
REQUIRED = (
    "accounts.activity",
    "accounts.linked",
    "funds.invest",
    "portfolio.dashboard",
)


def _capability(entry: dict[str, Any]) -> str:
    request = entry["request"]
    return QUANTBASE_CONTRACT.route(request["method"], request["url"]).capability


def _subject(entry: dict[str, Any]) -> tuple[str, str]:
    return _capability(entry), urlsplit(entry["request"]["url"]).query


def manifest(
    recordings: Sequence[Path], cutoff: str, reference: str, hars: Path
) -> dict[str, object]:
    """Copy each finished recording's HAR into ``hars`` and describe what they hold."""

    hars.mkdir(parents=True)
    files, starts, ends = [], [], []
    responses: collections.Counter[str] = collections.Counter()
    records: collections.Counter[str] = collections.Counter()
    for number, root in enumerate(recordings, start=1):
        record = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        if record["status"] != "CAPTURE_COMPLETE":
            raise ValueError(f"recording {root} is {record['status']}")
        starts.append(record["started_at"])
        ends.append(record["finished_at"])
        har = hars / f"{number}-{record['har_name']}"
        source = root / "har" / record["har_name"]
        if number == 1:
            shutil.copy2(source, har)
            document = json.loads(har.read_bytes())
            seen = {_subject(e) for e in document["log"]["entries"]}
        else:  # a later pass only adds funds: a second copy of a response would conflict
            document = json.loads(source.read_bytes())
            document["log"]["entries"] = [
                e
                for e in document["log"]["entries"]
                if _capability(e).startswith("funds.") and _subject(e) not in seen
            ]
            seen |= {_subject(e) for e in document["log"]["entries"]}
            if not document["log"]["entries"]:
                continue
            har.write_text(json.dumps(document), encoding="utf-8")
        files.append(
            {"name": har.name, "sha256": hashlib.sha256(har.read_bytes()).hexdigest()}
        )
        for entry in json.loads(har.read_bytes())["log"]["entries"]:
            name, content = _capability(entry), entry["response"]["content"]
            text = content["text"]
            if content.get("encoding") == "base64":
                text = base64.b64decode(text).decode()
            responses[name] += 1
            body = json.loads(text)  # no records key: a list counts its rows
            records[name] += len(body) if isinstance(body, list) else 1
    if missing := [name for name in REQUIRED if not responses[name]]:
        raise ValueError(f"the recording holds no {', '.join(missing)}")
    captured = min(starts)
    return {
        "schema_version": 1,
        "provider_id": "quantbase",
        "provenance": {
            "kind": intake.PROVENANCE_KIND,
            "approval_reference": reference,
        },
        "capture_files": files,
        "session": {"captured_at": captured, "expires_at": max(ends)},
        "window": {"start": "2022-01-01", "end": max(captured[:10], cutoff)},
        "window_fields": ["date", "time"],
        "cutoff": cutoff,
        "nav_grid": {
            "anchor": "2022-04-03",
            "step_days": 5,
            "capabilities": ["funds.invest", "portfolio.dashboard"],
        },
        "capabilities": {
            name: {
                "expected_responses": responses[name],
                "expected_records": records[name],
                "records_key": None,
            }
            for name in sorted(responses)
        },
        "ignored_origins": [],
    }


def convert(
    recordings: Sequence[Path], cutoff: str, reference: str, work: Path, out: Path
) -> list[str]:
    """CSVs under ``out/quantbase-har-csv/<intake id>``; the warnings for the release."""

    work.mkdir(parents=True, exist_ok=True)
    attempt = len(list(work.glob("hars-*"))) + 1
    hars = work / f"hars-{attempt}"
    document = manifest(recordings, cutoff, reference, hars)
    path = work / f"intake-manifest-{attempt}.json"
    path.write_text(json.dumps(document, indent=1), encoding="utf-8")
    (work / "intake").mkdir(exist_ok=True)
    staged = intake.stage_intake(path, hars, work / "intake")
    folder = Path(str(staged["intake_dir"]))
    intake.parse_intake(folder)
    intake.verify_intake(folder)
    warnings = []
    exception = None
    captured = str(document["session"]["captured_at"])[:10]  # type: ignore[index]
    if captured > cutoff:
        exception = f"capture {captured} after the {cutoff} cutoff - {reference}"
        warnings.append(f"Quantbase: snapshot exception: {exception}")
    arguments = (folder, out, "account-level", exception, True)
    out.mkdir(parents=True, exist_ok=True)
    converter.convert(*arguments)
    converter.verify_conversion(*arguments)
    report = next((out / "quantbase-har-csv").glob("*/conversion-report.json"))
    if json.loads(report.read_bytes()).get("allow_provider_drift"):
        warnings.append(f"Quantbase: provider fields were dropped, named in {report}")
    return warnings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n", 1)[0])
    parser.add_argument("--recording", type=Path, action="append", required=True)
    parser.add_argument("--cutoff", required=True)
    parser.add_argument("--reference", required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    for folder in (args.work, *args.recording):
        if "OneDrive" in str(folder) or " - Documents" in str(folder):
            print(f"quantbase-intake: FAIL: {folder} is synced; it holds login data")
            return 1
    try:
        said = io.StringIO()  # the converter's own summary is kept off the console
        with contextlib.redirect_stdout(said):
            warnings = convert(
                args.recording, args.cutoff, args.reference, args.work, args.out
            )
    except (OSError, ValueError, KeyError) as exc:
        print(f"quantbase-intake: FAIL: {type(exc).__name__}: {str(exc)[:400]}")
        return 1
    for line in warnings:
        print(f"WARNING {line}")
    if warnings:
        with (args.work / "warnings.txt").open("a", encoding="utf-8") as handle:
            handle.write("".join(f"{line}\n" for line in warnings))
    return 0


if __name__ == "__main__":
    sys.exit(main())
