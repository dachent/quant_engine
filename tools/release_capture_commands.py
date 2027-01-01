"""Run the capture tools with arguments taken from the repo, the cutoff, the previous release and run.

``contracts/capture-sources-v1.json`` holds each source's ``commands``; the values in braces are
resolved here, just before the step that uses them.  A step is an argv list, ``{"argv", "alongside",
"cwd"}``, ``copy-previous`` (a closed or derived source) or ``owner-files`` (the owner's export).

Also: the counts a provider or tool wrote beside its download, checked against the files.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
from urllib.parse import quote
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parents[1]
Runner = Callable[[Sequence[str], Path], int]
_PLACEHOLDER = re.compile(r"\{([a-z_0-9]+)(?::([^{}]*))?\}")


def run_process(argv: Sequence[str], cwd: Path) -> int:
    return subprocess.run(list(argv), cwd=cwd, check=False).returncode  # noqa: S603


def _newest(base: Path, pattern: str) -> Path:
    found = sorted(base.rglob(pattern), key=lambda p: p.stat().st_mtime)
    if not found:
        raise ValueError(f"no {pattern} under {base}")
    return found[-1]


class Params:
    """One source's values for one run folder.  Each is looked up only when a command names it."""

    def __init__(
        self,
        spec: Mapping,
        config: Mapping,
        cutoff: str,
        source_id: str,
        port: int | None,
        out: Path,
        evidence: Path,
        inventory: Mapping[str, int],
    ) -> None:
        self.spec, self.config, self.cutoff = spec, config, cutoff
        self.source_id, self.port, self.out = source_id, port, out
        self.work = evidence / "_work" / source_id / out.name
        self.evidence = evidence
        self.inventory = inventory
        self.stamp = f"{datetime.now(timezone.utc):%H%M%S%f}"

    def previous_root(self) -> Path:
        if self.config.get("previous_evidence_root"):
            return Path(self.config["previous_evidence_root"])
        run = json.loads(Path(self.config["previous_run"]).read_text("utf-8-sig"))
        return Path(run["evidence_root"])

    def previous(self, pattern: str) -> Path:
        base = self.previous_root() / self.source_id
        found = sorted(base.rglob(pattern), key=lambda p: p.stat().st_mtime)
        if not found:
            raise ValueError(f"the previous run has no {pattern} under {base}")
        return found[-1]

    def names(self, pattern: str) -> list[str]:
        found = sorted(
            {m[1] for n in self.inventory if (m := re.fullmatch(pattern, n))}
        )
        if not found:
            raise ValueError(f"the last release has no file like {pattern}")
        return found

    def value(self, name: str, arg: str | None) -> str | list[str]:
        day = date.fromisoformat(self.cutoff)
        if name == "sha256":
            return hashlib.sha256(Path(str(arg)).read_bytes()).hexdigest()
        if name == "prev":
            return str(self.previous(str(arg)))
        if name == "schwab_run":
            base = self.evidence / "schwab_balances_nav"
            return str(_newest(base, "raw/holdings.v2.json").parents[1])
        if name == "crosswalk":
            if self.config.get("schwab_crosswalk"):
                return str(self.config["schwab_crosswalk"])
            base = self.evidence / "_work" / "schwab_balances_nav"
            return str(_newest(base, "crosswalk.json"))
        if name == "previous_schwab_refresh":
            if self.config.get("previous_schwab_refresh"):
                return str(self.config["previous_schwab_refresh"])
            run = Path(self.config["previous_run"])
            world = json.loads(run.read_text("utf-8-sig")).get("world") or run.parent
            base = Path(world) / "kept" / "dataSchwab" / "source-runs"
            found = sorted(base.glob("refresh-*"))
            if not found:
                raise ValueError(f"no previous Schwab refresh under {base}")
            return str(found[-1])
        if name == "schwab_retained":
            return str(self.previous("transactions/manifest.json").parent)
        if name == "price_start":
            with self.previous("prices-a.csv").open(encoding="utf-8-sig") as handle:
                rows = list(csv.reader(handle))
            column = [h.lower() for h in rows[0]].index("date")
            return min(row[column] for row in rows[1:] if row)[:10]
        if name in ("ibkr_first_day", "ibkr_labels"):
            plan = json.loads(self.previous("plan.json").read_bytes())
            if name == "ibkr_labels":
                labels = plan["expected_account_labels"]
                return [a for label in labels for a in ("--label", label)]
            last = max(r["window_to"] for r in plan["requests"])
            return (date.fromisoformat(last) + timedelta(days=1)).isoformat()
        if name == "zf_accounts":
            return ",".join(self.names(r"schwab-balances-(\d+)\.txt"))
        if name == "p123_books":
            designers = set(self.names(r"r2g_(\d+)_dm_true\.json"))
            books = self.names(r"strategy_(\d+)_perf\.csv")
            return [a for b in books if b not in designers for a in ("--book", b)]
        if name == "p123_routes":
            own = self.spec["params"]["p123_investment_id"]
            kinds = {
                "designer_model": self.names(r"r2g_(\d+)_dm_true\.json"),
                "designer_perf_full": self.names(r"r2g_(\d+)_dm_true\.json"),
                "designer_holdings": self.names(r"r2g_(\d+)_dm_true\.json"),
                "designer_transactions": self.names(r"r2g_(\d+)_dm_true\.json"),
                "investment_perfdata": [own],
                "investment_resource": [own],
                "investment_holdings": [own],
                "investment_trans_csv": [own],
                "book_port_summary": self.names(r"book_(\d+)_port_summary\.html"),
            }
            return [
                a
                for k, ids in kinds.items()
                for i in ids
                for a in ("--route", f"{k}:{i}")
            ]
        if name == "funds_allowlist":  # the funds the last capture showed as held
            path = self.work / "funds.json"
            if not path.is_file():
                with self.previous("dashboard_Total_holdings.csv").open(
                    encoding="utf-8-sig", newline=""
                ) as handle:
                    held = [row["symbol"] for row in csv.DictReader(handle)]
                url = "https://app.getquantbase.com/fund/details/"
                pages = [
                    {"url": url + quote(fund, safe=""), "label": f"fund-{number}"}
                    for number, fund in enumerate(held)
                ]
                document = {"schema_version": 1, "dwell_seconds": 30, "pages": pages}
                path.write_text(json.dumps(document), encoding="utf-8")
            return path.as_posix()
        if (
            name == "p123_reference"
        ):  # an earlier trade index, when the config names one
            path = self.config.get("p123_reference_index")
            return ["--reference-index", path] if path else []
        if name == "tt_tokens":  # else the tool reads its own environment variables
            path = self.config.get("tt_tokens_file")
            return ["--tokens-file", path] if path else []
        if name == "credentials":  # secret names only, never a value
            path = self.work / "credentials.toml"
            lines = self.spec["credential_files"][self.source_id]
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return str(path)
        fixed = {
            "evidence": self.evidence.as_posix(),
            "captures": Path(self.config.get("captures") or "").as_posix(),
            "out": self.out.as_posix(),
            "work": self.work.as_posix(),
            "repo": REPO.as_posix(),
            "cutoff": self.cutoff,
            "cutoff8": f"{day:%Y%m%d}",
            "mmdd": f"{day:%m%d}",
            "cutoff_next": (day + timedelta(days=1)).isoformat(),
            "today": date.today().isoformat(),
            "today_et": datetime.now(ZoneInfo("America/New_York")).date().isoformat(),
            "deadline": f"{datetime.now(timezone.utc) + timedelta(hours=2):%Y-%m-%dT%H:%M:%SZ}",
            "stamp": self.stamp,
            "port": str(self.port),
            "cdp": f"http://127.0.0.1:{self.port}",
        }
        return fixed[name]

    def fill(self, template: str) -> str | list[str]:
        text = template
        while match := _PLACEHOLDER.search(text):
            value = self.value(match[1], match[2])
            if isinstance(value, list):
                if match[0] != template:
                    raise ValueError(f"{match[0]} must stand alone")
                return value
            text = text[: match.start()] + value + text[match.end() :]
        return text

    def argv(self, template: Sequence[str]) -> list[str]:
        head, *rest = template
        python = self.config.get("capture_python", {}).get(self.source_id)
        out = [python or sys.executable]
        out += ["-m"] if head == "-m" else [str(REPO / head)]
        for item in rest:
            value = self.fill(item)
            out += value if isinstance(value, list) else [value]
        return out


def capture(params: Params, runner: Runner = run_process) -> str:
    """Every step of the source into ``params.out``; the first failure's text, or ""."""

    steps = params.spec["commands"].get(params.source_id)
    if not steps:
        return f"{params.source_id}: the contract has no capture command"
    params.work.mkdir(parents=True, exist_ok=True)
    for sub in ("receipts", "staging"):  # the Flex client wants them to exist
        if params.source_id == "ibkr_flex_history":
            (params.out / sub).mkdir(parents=True, exist_ok=True)
    try:
        for step in steps:
            if step == "copy-previous":
                last = params.previous("capture-manifest.json").parent
                shutil.copytree(
                    last,
                    params.out,
                    dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns("capture-manifest.json"),
                )
            elif step == "owner-files":
                for pattern in params.spec["owner_files"][params.source_id]:
                    drop = owner_drop(params)
                    found = sorted(drop.glob(pattern))
                    if not found:
                        return f"{params.source_id}: PUT {pattern} into {drop}"
                    for path in found:
                        shutil.copy2(path, params.out / path.name)
            elif code := _step(params, step, runner):
                return f"{params.source_id}: capture command exited {code}"
    except (OSError, KeyError, ValueError) as exc:
        return f"{params.source_id}: {type(exc).__name__}: {exc}"
    return ""


def _step(params: Params, step: Sequence[str] | Mapping, runner: Runner) -> int:
    if isinstance(step, Mapping):
        argv, cwd = step["argv"], params.fill(step.get("cwd", "{repo}"))
        beside = step.get("alongside")
    else:
        argv, cwd, beside = step, REPO.as_posix(), None
    folder = Path(str(cwd))
    if not beside:
        return runner(params.argv(argv), folder)
    codes: list[int] = []  # the recorder listens while the navigator drives
    second = params.argv(beside)
    first = params.argv(argv)
    thread = threading.Thread(target=lambda: codes.append(runner(first, folder)))
    thread.start()
    code = runner(second, folder)
    thread.join()
    return code or (codes[0] if codes else 1)


def compose(params: Params, step: Sequence[str], runner: Runner) -> str:
    """Build the provider's spec from its captures; an unfinished or outdated folder is moved aside."""

    try:
        argv = params.argv(step)
        out = Path(argv[argv.index("--out") + 1])
        if out.is_dir():
            set_aside(Path(params.config["captures"]), out, params.stamp)
        code = runner(argv, REPO)
    except (OSError, KeyError, ValueError) as exc:
        return f"compose: {type(exc).__name__}: {exc}"
    return f"compose: {Path(argv[1]).name} exited {code}" if code else ""


def warnings(evidence: Path, captures: Path | None) -> list[str]:
    """What a capture tool waived or left out, for the person to read; none of it stops the run."""

    found = list((evidence / "_work").rglob("warnings.txt"))
    if captures:
        found += list(captures.glob("data*/source-runs/*/warnings.txt"))
    return list(
        dict.fromkeys(
            line for path in found for line in path.read_text("utf-8").splitlines()
        )
    )


def owner_drop(params: Params) -> Path:
    return params.work.parents[2] / "owner" / params.source_id


def set_aside(captures: Path, path: Path, stamp: str) -> None:
    """Move, never delete: ``captures/_superseded/<stamp>/<the same relative path>``."""

    target = captures / "_superseded" / stamp / path.relative_to(captures)
    target.parent.mkdir(parents=True, exist_ok=True)
    path.rename(target)


def place(params: Params, captures: Path) -> None:
    """Copy the download to where the provider build reads it.  Nothing is overwritten."""

    for pattern, folder in params.spec.get("place", {}).get(params.source_id, []):
        target = captures / str(params.fill(folder))
        for found in sorted(params.out.glob(pattern)):
            if params.source_id in params.spec.get("place_one", []):
                # the build takes exactly one folder here: move an earlier attempt aside
                for old in list(target.glob("*")):
                    set_aside(captures, old, params.stamp)
            for path in [found] if found.is_file() else sorted(found.rglob("*")):
                if path.is_file():
                    dest = target / path.relative_to(found.parent)
                    if not dest.exists():
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(path, dest)


def _rows(path: Path) -> int:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        return max(sum(1 for row in csv.reader(handle) if row) - 1, 0)


def count_gaps(folder: Path) -> list[str]:
    """Files that disagree with the count, size or hash their own download recorded.

    This is what catches a text or CSV file cut at a line break, where the file alone looks whole."""

    bad: list[str] = []

    def held(record: Path, path: Path, **want: object) -> None:
        if not path.is_file():
            bad.append(f"REMOVED {path} (named by {record.name})")
            return
        have = {
            "rows": lambda: _rows(path),
            "size": lambda: path.stat().st_size,
            "sha": lambda: hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        for key, value in want.items():
            if value not in (None, "") and str(have[key]()) != str(value):
                bad.append(f"COUNT_MISMATCH {key} {path} (says {value}, {record.name})")

    for record in sorted(folder.rglob("*")) if folder.is_dir() else []:
        try:
            if record.name == "conversion-report.json":
                for item in json.loads(record.read_bytes())["datasets"]:
                    folder_of = record.parent / "source" / "csv"
                    if not folder_of.is_dir():
                        folder_of = record.parent
                    held(record, folder_of / item["name"], rows=item["rows"])
            elif record.name == "dataset_manifest.csv":
                with record.open(encoding="utf-8-sig", newline="") as handle:
                    for item in csv.DictReader(handle):
                        folder_of = (
                            record.parent.parent / "csv"
                        )  # reports/ sits beside csv/
                        if not folder_of.is_dir():
                            folder_of = record.parent
                        path = folder_of / f"{item['dataset']}.csv"
                        held(record, path, rows=item["row_count"])
            elif record.name == "p123-fetch-manifest.json":
                doc = json.loads(record.read_bytes())
                for item in doc.get("routes", []) + doc.get("files", []):
                    if item.get("relative_path"):
                        path = record.parent / doc["capture_directory"]
                        held(
                            record,
                            path / item["relative_path"],
                            size=item.get("size_bytes"),
                            sha=item.get("sha256"),
                        )
            elif record.name == "SHA256SUMS.txt":
                for line in record.read_text(encoding="utf-8-sig").splitlines():
                    if parts := line.split(maxsplit=1):
                        held(record, record.parent / parts[1].lstrip("*"), sha=parts[0])
        except (OSError, ValueError, KeyError, TypeError):
            bad.append(f"UNREADABLE {record}")
    return bad
