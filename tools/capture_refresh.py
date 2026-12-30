"""Capture refresh (#913): every missing or stale item of every source, one table, every login at once.

Attended period-refresh step (``docs/period-refresh-runbook.md``), not a CI job: CI has no credentials or windows.
Read-only: the CDP probe only lists tabs (one GET to loopback, no proxy) and reads their URLs; the vault probe only
reports success; the public probe is one GET of the declared URL.

    python tools/capture_refresh.py --cutoff 2026-11-06 --pins <pins.json> --evidence-root <dir> [--contracts <file>]
    python tools/capture_refresh.py --record <run dir> --source <source_id> --cutoff 2026-11-06
        (IBKR also needs --since <the last release's cutoff>: its statements are pulled day by day)

``--record`` writes the S2 manifest of a finished capture run, ``<evidence root>/<source_id>/<run>/``, and at once checks
the source: every item there, new enough, numbers closing. ``KEEP <LOGIN> OPEN`` (exit 1) names what to download again;
``RELEASE <LOGIN>`` (exit 0) is the only signal that a login may be let go. The table counts only recorded runs.

Exit code: 0 fresh; 3 owner action needed (login, window, credential, unreachable, probe error, a file only the owner
can export; the table names the owner step); 4 ready to capture; 5 only not-wired or unverifiable-by-design sources remain.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import date
import json
import re
from pathlib import Path
import subprocess
import sys
from typing import Any
import urllib.error
import urllib.request
from urllib.parse import urlsplit

try:  # run as a script or imported as ``tools.capture_refresh``
    import capture_required_list
    from capture_inventory import shortfalls
    from capture_pipeline import (
        MANIFEST_NAME,
        WINDOW_ABSENT,
        WINDOW_LOGIN_WALL,
        WINDOW_OK,
        CaptureRefused,
        Source,
        hash_files,
        item_gaps,
        item_warnings,
        load_sources,
        refresh_table,
    )
except ImportError:  # pragma: no cover
    from tools import capture_required_list
    from tools.capture_inventory import shortfalls
    from tools.capture_pipeline import (
        MANIFEST_NAME,
        WINDOW_ABSENT,
        WINDOW_LOGIN_WALL,
        WINDOW_OK,
        CaptureRefused,
        Source,
        hash_files,
        item_gaps,
        item_warnings,
        load_sources,
        refresh_table,
    )

# what the last published release captured: a login is kept until a new capture has all of it
INVENTORY = Path(__file__).resolve().parents[1] / "contracts/capture-inventory-v1.json"
LOGIN_PATH_MARKERS = (
    "login",
    "signin",
    "sign-in",
    "signon",
    "logon",
    "sso",
    "oauth",
    "session-expired",
    "timeout",
    "timedout",
)
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _host_matches(url: str, suffixes: Sequence[str]) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:  # one malformed tab URL must not break every source
        return False
    return any(host == s or host.endswith("." + s) for s in suffixes)


def _is_wall(url: str) -> bool:
    """A login/sign-on/SSO/timeout page by its path SEGMENTS, or a login marker in the query or fragment."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    segments = [s for s in re.split(r"[/#?&=]+", parts.path.lower()) if s]
    tail = (parts.query + " " + parts.fragment).lower()
    return any(s in LOGIN_PATH_MARKERS for s in segments) or any(
        m in tail for m in ("login", "signin", "signon", "sso")
    )


def cdp_window_state(
    source: Source,
    *,
    fetch: Callable[[int], Sequence[Mapping[str, Any]]] | None = None,
) -> str:
    """Read-only. Only tabs whose HOST is one of the source's declared ``window_hosts`` count (another site, a new-tab page
    or a query string that merely mentions the provider never does). No such tab: ABSENT. A matching tab on a login /
    sign-on / SSO / timeout path (or with such a marker in its query or fragment) is a wall; the window is OK only when
    at least one matching tab is not a wall. A bad CDP reply is ABSENT (never an exception). This is URL evidence only:
    a public page on the same domain still reads OK, and the stage re-checks the page it lands on (``expect`` marker)."""
    if source.cdp_port is None or not source.window_hosts:
        return WINDOW_ABSENT
    try:
        if fetch is None:
            with _NO_PROXY.open(
                f"http://127.0.0.1:{source.cdp_port}/json", timeout=3
            ) as resp:
                tabs = json.load(resp)
        else:
            tabs = fetch(source.cdp_port)
        if not isinstance(tabs, list):
            return WINDOW_ABSENT
    except (OSError, ValueError):
        return WINDOW_ABSENT
    mine = [
        str(t.get("url", ""))
        for t in tabs
        if isinstance(t, dict)
        and t.get("type") == "page"
        and _host_matches(str(t.get("url", "")), source.window_hosts)
    ]
    if not mine:
        return WINDOW_ABSENT
    return WINDOW_LOGIN_WALL if all(_is_wall(u) for u in mine) else WINDOW_OK


def vault_ok(secret: str) -> bool:
    """The sanctioned reader only; its output is discarded, only the exit code is used."""
    kvget = Path("C:/Dev/bin/kvget.ps1")
    if not kvget.exists() or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", secret
    ):
        return False
    try:
        r = subprocess.run(  # noqa: S603
            ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(kvget), secret],
            capture_output=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def http_ok(source: Source) -> bool:
    """One GET of the declared probe URL, no proxy, any HTTP answer counts as reachable."""
    if not source.probe_url:
        return False
    try:
        with _NO_PROXY.open(source.probe_url, timeout=10):
            return True
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False


def cmdkey_ok(name: str) -> bool:
    """Existence of a Windows credential-manager target, never its secret (``cmdkey /list:<target>`` prints only the
    target, type and user)."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", name):
        return False
    try:
        r = subprocess.run(  # noqa: S603
            ["cmdkey", f"/list:{name}"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and "target:" in r.stdout.lower()


def format_table(rows: list[dict[str, str]]) -> str:
    head = ("login", "source", "item", "reason", "status", "as_of", "owner_step")
    width = (
        [max(len(h), *(len(r[h]) for r in rows)) for h in head]
        if rows
        else [len(h) for h in head]
    )

    def line(vals: Sequence[str]) -> str:
        return "  ".join(v.ljust(w) for v, w in zip(vals, width, strict=True)).rstrip()

    return "\n".join([line(head), *(line([r[h] for h in head]) for r in rows)])


def exit_code(rows: list[dict[str, str]]) -> int:
    """0 every source fresh; 3 the owner has something to do (login, window, credential, unreachable source, probe error:
    ask for all of them in one message); 4 nothing for the owner but at least one source is ready to be captured; 5 only
    sources that cannot run yet (stage not wired) or cannot be checked by design remain."""
    owner = (
        "BLOCKED_LOGIN",
        "BLOCKED_NO_WINDOW",
        "BLOCKED_CREDENTIAL",
        "BLOCKED_UNREACHABLE",
        "BLOCKED_PROBE_ERROR",
        "NO_CAPTURE_TOOL",  # exported by hand, so only the owner can supply it
    )
    statuses = {r["status"] for r in rows}
    if statuses & set(owner):
        return 3
    if "READY" in statuses:
        return 4
    return 5 if statuses - {"SKIP_FRESH"} else 0


def load_pins(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    doc = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(doc, dict)
        or doc.get("schema_version") != 2
        or not isinstance(doc.get("pins"), dict)
    ):
        raise SystemExit("PIN_SCHEMA: refusing to treat an unknown pin file as empty")
    return doc["pins"]  # type: ignore[no-any-return]


def verdict(rows: Sequence[Mapping[str, str]]) -> str:
    gaps = [r for r in rows if r["item"] != "*"]
    if not gaps:
        return "ITEMS COMPLETE: every declared item reaches the cutoff"
    logins = sorted({r["login"] for r in gaps} - {"-"})
    by_hand = "".join(
        f"CANNOT PROCEED: {r['item']} is {'missing' if not r['as_of'] else 'too old, it ends ' + r['as_of']}. "
        f"{r['owner_step']}\n"
        for r in gaps
        if r["status"] == "NO_CAPTURE_TOOL"
    )
    return by_hand + (
        f"NOT READY TO BUILD: {len(gaps)} item(s) missing or stale; "
        f"logins: {', '.join(logins) or 'none'}"
    )


def record(run_dir: Path, source: Source) -> int:
    """S2 for a finished run. The capture day is the day of its OLDEST file, so recording late never makes a run newer.

    shortcut: a copy that resets file times looks newer, record the run where the tool wrote it."""
    run = run_dir.resolve()
    if run.parent.name != source.source_id:
        raise CaptureRefused("RUN_DIR_NOT_UNDER_SOURCE", source.source_id)
    times = [p.stat().st_mtime for p in run.rglob("*") if p.is_file()]
    if not times:
        raise CaptureRefused("EMPTY_CAPTURE", source.source_id)
    day = date.fromtimestamp(min(times)).isoformat()
    doc = hash_files(run, run / MANIFEST_NAME, source_id=source.source_id, captured_on=day, tool=source.stage_tool or source.source_id)  # fmt: skip
    print(f"recorded {len(doc['files'])} file(s) of {source.source_id}, captured {day}")
    return 0


def ibkr_first_day(run_dir: Path) -> str:
    """The first day the run's Flex statements report, ISO."""
    days = [
        f"{d[:4]}-{d[4:6]}-{d[6:]}"
        for file in run_dir.rglob("*statement.xml")
        for d in re.findall(r'reportDate="(\d{8})"', file.read_text(encoding="utf-8"))
    ]
    return min(days, default="")


def release_login(
    source: Source,
    sources: Mapping[str, Source],
    evidence_root: Path,
    cutoff: str,
    late: Sequence[tuple[str, str, str, str]] = (),
) -> int:
    """QC right after the extract, while the login is live: 0 only when nothing behind this login is missing or wrong."""
    login = source.provider if source.login_stop else source.source_id
    behind = [s for s in sources.values() if s.login_stop and s.provider == login]
    gaps = [*late] + [
        (s.source_id, item.item_id, reason, end)
        for s in behind or [source]
        for item, reason, end in item_gaps(
            s, pins={}, evidence_root=evidence_root, cutoff=cutoff
        )
    ]
    for s in behind or [source]:
        for item, _, end in item_warnings(
            s, pins={}, evidence_root=evidence_root, cutoff=cutoff
        ):
            print(f"  WARNING {s.source_id}  {item.item_id}  ends {end}")
    # fewer files than last release is reported, not held: the contract items above are what a build needs
    if INVENTORY.is_file():
        expected = json.loads(INVENTORY.read_text(encoding="utf-8"))
        for s in behind or [source]:
            for name, reason in shortfalls(
                expected.get(s.source_id, {}), evidence_root / s.source_id
            ):
                print(f"  WARNING {s.source_id}  {name}  {reason}")
    for gap in gaps:
        print("  " + "  ".join(gap).rstrip())
    if gaps:
        print(f"KEEP {login} OPEN: {len(gaps)} item(s) to download (again)")
        return 1
    print(f"RELEASE {login}: every item is here and its numbers close")
    return 0


def main(argv: list[str] | None = None) -> int:
    global INVENTORY
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--cutoff")
    ap.add_argument("--pins", type=Path)
    ap.add_argument("--evidence-root", type=Path)
    ap.add_argument("--record", type=Path, metavar="RUN_DIR")
    ap.add_argument("--source")
    ap.add_argument("--since", help="the last release's cutoff (IBKR)")
    ap.add_argument(
        "--contracts",
        type=Path,
        default=Path(__file__).resolve().parents[1]
        / "contracts"
        / "capture-sources-v1.json",
    )
    ap.add_argument("--data-root", type=Path, help="holds the last release's record")
    a = ap.parse_args(argv)
    # first, before any login is printed: everything the last release read has a capture source
    try:
        INVENTORY = capture_required_list.check(a.data_root)
    except capture_required_list.GateError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    sources = load_sources(a.contracts, repo_root=Path(__file__).resolve().parents[1])
    if a.record:
        if a.source not in sources:
            ap.error("--record needs --source, one of: " + ", ".join(sorted(sources)))
        if not a.cutoff:
            ap.error("--record needs --cutoff: the QC runs with it")
        ibkr = a.source == "ibkr_flex_history"
        if ibkr and not a.since:
            ap.error("IBKR needs --since: the last release's cutoff")
        try:
            record(a.record, sources[a.source])
            first = ibkr_first_day(a.record) if ibkr else ""
            late = (
                [(a.source, "ibkr_flex_statement", "ITEM_STARTS_LATE", first)]
                if ibkr and not "" < first <= a.since
                else []
            )
            return release_login(
                sources[a.source],
                sources,
                a.record.resolve().parents[1],
                a.cutoff,
                late,
            )
        except CaptureRefused as exc:
            hint = (
                " (a tool wrote its own manifest here: record the directory above it)"
            )
            print(f"refused: {exc}{hint if exc.code == 'CREATE_ONLY_EXISTS' else ''}")
            return 2
    if not (a.cutoff and a.pins and a.evidence_root):
        ap.error("--cutoff, --pins and --evidence-root are required")
    rows = refresh_table(
        sources,
        pins=load_pins(a.pins),
        cutoff=a.cutoff,
        window_state=cdp_window_state,
        vault_ok=vault_ok,
        http_ok=http_ok,
        store_ok=cmdkey_ok,
        evidence_root=a.evidence_root,
    )
    print(format_table(rows))
    print(verdict(rows))
    return exit_code(rows)


if __name__ == "__main__":
    sys.exit(main())
