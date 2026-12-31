"""Release cycle manifest: validate it, resolve it against the run's roots, print its ids.

RELEASE-DRIVER-001, hand-script replacement block B0. One hash-pinned manifest per release cycle
(``schemas/portfolio/release-cycle-manifest.schema.json``) declares the cutoff, the evaluation date,
the provider generations, the native finality-evidence files, the strategy evidence, the cost inputs
and the public bundle roots. Every path in it is a ``{root_key, relative}`` pair; the directories the
root keys stand for are supplied by the run (``--root KEY=DIR`` or ``--roots-file``), so no absolute
path, workstation name or real generation id lives in this module or in a committed spec.

``validate``   schema and static rules; with roots given, also every file, hash and generation.
``resolve``    full verification, then the resolved-cycle JSON
               (``schemas/portfolio/release-resolved-cycle.schema.json``) written create-only
               (``--out``) or printed. Later blocks read that file, not this module.
``print-ids``  the cycle id, dates and the generation id per provider as one JSON line.

A missing file, a hash or size mismatch, two candidate generations, a path leaving its root, an
unknown root key or a finality rule violation is a refusal (exit 1, ``CODE: detail`` on stderr).
There is no fallback and no guessing. Exit 2 is a usage error.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from zoneinfo import ZoneInfo

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_SCHEMA = (
    REPO_ROOT / "schemas" / "portfolio" / "release-cycle-manifest.schema.json"
)
RESOLVED_SCHEMA = (
    REPO_ROOT / "schemas" / "portfolio" / "release-resolved-cycle.schema.json"
)
RESOLVED_VERSION = "qe-release-resolved-cycle/1"

# Cutoff policy: the delivery cutoff is the end of the last COMPLETE NYSE trading day (New York),
# resolved when the refresh STARTS (``refresh_started_at_utc``) and fixed for the cycle. A cutoff
# that differs needs an explicit owner instruction (``cutoff_owner_instruction``) recorded here.
NEW_YORK = ZoneInfo("America/New_York")
# Regular close; early closes are not modelled, so a half day counts as complete a little late.
SESSION_CLOSE = time(16, 0)
CUTOFF_OVERRIDE_FIELD = "cutoff_owner_instruction"
CUTOFF_OK = "MATCHES_LAST_COMPLETE_NYSE_DAY"
CUTOFF_OVERRIDDEN = "OWNER_INSTRUCTION"
CUTOFF_LEGACY = "NOT_CHECKED_LEGACY"
# R1, R2, R2.1 and R2.2 were declared before the rule existed: a manifest whose cutoff is not after
# this date may omit refresh_started_at_utc; any later cutoff must carry it (or an owner instruction).
LEGACY_LAST_CUTOFF = date(2026, 9, 17)

GENERATION_MANIFEST = "GENERATION_MANIFEST"
SELECTED_SOURCE_ARTIFACT = "SELECTED_SOURCE_ARTIFACT"
CYCLE_MANIFEST_NATIVE = "CYCLE_MANIFEST_NATIVE"
# Where a provider's finality evidence comes from is declared per provider in the manifest
# (``finality_source``) and pinned to the right value per provider id by the schema: a finite
# provider's evidence is its generation manifest; one provider's is a source artifact the selected
# manifest names (B1 reads it); the native-evidence providers need the file the manifest pins.

_ROOT_KEY = re.compile(r"^[a-z][a-z0-9_-]{0,47}$")
_DRIVE = re.compile(r"^[A-Za-z]:")


class CycleManifestError(Exception):
    """A refusal. ``code`` is the message class; ``str(error)`` is ``CODE: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_json(path: Path) -> Any:
    return json.loads(path.read_bytes())


def schema_errors(manifest: Any) -> list[str]:
    import jsonschema  # type: ignore[import-untyped]

    validator = jsonschema.Draft202012Validator(_read_json(MANIFEST_SCHEMA))
    return sorted(
        f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}"
        for e in validator.iter_errors(manifest)
    )


def _relative_parts(relative: str, what: str) -> tuple[str, ...]:
    bad = (
        "\\" in relative
        or relative.startswith("/")
        or _DRIVE.match(relative) is not None
        or any(part in {"", ".", ".."} for part in relative.split("/"))
    )
    if bad:
        raise CycleManifestError(
            "PATH_ESCAPES_ROOT",
            f"{what}: {relative!r} is not a plain relative path with '/' separators",
        )
    return tuple(relative.split("/"))


def _day(value: str, what: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise CycleManifestError(
            "DATE_INVALID", f"{what}: {value!r} is not a calendar date"
        ) from exc


_CAPTURE_TIMESTAMP = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})$"
)


def normalize_capture_timestamp(value: str, what: str) -> str:
    """The capture instant in UTC, keeping every microsecond the capture recorded.

    Accepted: ``YYYY-MM-DDTHH:MM:SS`` plus optional fractional seconds plus ``Z`` or a numeric
    offset. A numeric offset is converted to UTC and written ``+00:00``; ``Z`` stays ``Z``. The
    fraction is written as six digits when it is not zero. A naive timestamp or an impossible value
    is ``DATE_INVALID``. A fraction finer than a microsecond that is not all zero is
    ``DATE_PRECISION_LOST``: the provider ledger holds microseconds, so the digits cannot be kept
    and are never truncated.
    """

    match = _CAPTURE_TIMESTAMP.match(value)
    if match is None:
        raise CycleManifestError(
            "DATE_INVALID",
            f"{what}: {value!r} is not an ISO-8601 timestamp with a UTC offset",
        )
    seconds, fraction, zone = match.groups()
    fraction = fraction or ""
    if fraction[6:].strip("0"):
        raise CycleManifestError(
            "DATE_PRECISION_LOST",
            f"{what}: {value!r} is finer than a microsecond; the ledger cannot hold it",
        )
    micro = fraction[:6].ljust(6, "0")
    if zone != "Z" and (int(zone[1:3]) > 23 or int(zone[4:6]) > 59):
        raise CycleManifestError(
            "DATE_INVALID", f"{what}: {value!r} has an impossible UTC offset"
        )
    try:
        parsed = datetime.fromisoformat(
            f"{seconds}.{micro}{'+00:00' if zone == 'Z' else zone}"
        )
    except ValueError as exc:
        raise CycleManifestError(
            "DATE_INVALID", f"{what}: {value!r} is not a real timestamp"
        ) from exc
    utc = parsed.astimezone(timezone.utc)
    text = utc.replace(tzinfo=None).isoformat(
        timespec="microseconds" if utc.microsecond else "seconds"
    )
    return text + ("Z" if zone == "Z" else "+00:00")


def expected_cutoff(refresh_started_at_utc: str) -> date:
    """The last complete NYSE trading day as of the declared refresh start (New York clock)."""

    from quant_engine.core import is_nyse_trading_day, last_nyse_trading_day

    stamp = normalize_capture_timestamp(
        refresh_started_at_utc, "refresh_started_at_utc"
    )
    local = datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(NEW_YORK)
    today = local.date()
    if is_nyse_trading_day(today) and local.time() >= SESSION_CLOSE:
        return today
    return last_nyse_trading_day(today - timedelta(days=1))


def check_declared_cutoff(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    """The cutoff consistency check; ``None`` for a legacy manifest with no refresh start.

    Never blocks a recorded owner instruction; refuses a mismatch that carries none.
    """

    override = manifest.get(CUTOFF_OVERRIDE_FIELD)
    started = manifest.get("refresh_started_at_utc")
    if started is None:
        if override is not None:
            raise CycleManifestError(
                "CUTOFF_CHECK_NEEDS_REFRESH_START",
                f"{CUTOFF_OVERRIDE_FIELD} is only meaningful with refresh_started_at_utc",
            )
        if _day(manifest["cutoff"], "cutoff") > LEGACY_LAST_CUTOFF:
            raise CycleManifestError(
                "CUTOFF_CHECK_REQUIRED",
                f"cutoff {manifest['cutoff']} is after {LEGACY_LAST_CUTOFF} (the last cycle declared "
                "before the rule): declare refresh_started_at_utc so it can be checked against the "
                "last complete NYSE trading day",
            )
        return None
    expected = expected_cutoff(started).isoformat()
    record: dict[str, Any] = {
        "refresh_started_at_utc": normalize_capture_timestamp(
            started, "refresh_started_at_utc"
        ),
        "expected_cutoff": expected,
        "declared_cutoff": manifest["cutoff"],
    }
    if manifest["cutoff"] == expected:
        record["status"] = CUTOFF_OK
    elif override is not None:
        record["status"] = CUTOFF_OVERRIDDEN
        record["owner_instruction"] = override
    else:
        raise CycleManifestError(
            "CUTOFF_MISMATCH",
            f"declared cutoff {manifest['cutoff']} is not the last complete NYSE trading day "
            f"{expected} as of refresh start {record['refresh_started_at_utc']}; "
            f'if the owner instructed this cutoff, add "{CUTOFF_OVERRIDE_FIELD}": '
            '"<the owner instruction, quoted or referenced>" to the cycle manifest',
        )
    return record


def validate_static(manifest: Mapping[str, Any]) -> None:
    """Rules that need no filesystem: schema, dates, path syntax, finality evidence presence."""

    errors = schema_errors(manifest)
    if errors:
        raise CycleManifestError("SCHEMA", "; ".join(errors[:6]))
    dates = {
        "cutoff": _day(manifest["cutoff"], "cutoff"),
        "evaluated_on": _day(manifest["evaluated_on"], "evaluated_on"),
    }
    normalize_capture_timestamp(manifest["captured_at_utc"], "captured_at_utc")
    check_declared_cutoff(manifest)
    for provider_id, provider in manifest["providers"].items():
        if "finalized_through" in provider:
            _day(provider["finalized_through"], f"{provider_id}.finalized_through")
    if dates["cutoff"] > dates["evaluated_on"]:
        raise CycleManifestError(
            "DATE_ORDER",
            f"cutoff {manifest['cutoff']} is after evaluated_on {manifest['evaluated_on']}",
        )
    for provider_id, provider in manifest["providers"].items():
        late = provider["generation"]["mode"] == "latest_at_or_before"
        if "manifest_sha256" not in provider and not late:
            raise CycleManifestError(
                "MANIFEST_SHA256_REQUIRED",
                f"{provider_id}: only the latest_at_or_before mode may omit manifest_sha256",
            )
        if provider.get("cutoff_coverage") == "NOT_REQUIRED":
            if not provider.get("cutoff_coverage_reason"):
                raise CycleManifestError(
                    "COVERAGE_EXEMPTION_REASON",
                    f"{provider_id}: cutoff_coverage NOT_REQUIRED needs a cutoff_coverage_reason",
                )
        elif "cutoff_coverage_reason" in provider:
            raise CycleManifestError(
                "COVERAGE_EXEMPTION_REASON",
                f"{provider_id}: a cutoff_coverage_reason without a NOT_REQUIRED exemption",
            )
        needs = provider["finality_source"] != GENERATION_MANIFEST
        has = "finality_evidence" in provider
        if late and needs:
            # late binding: the capture stage's finality record supplies both values
            if has or "finalized_through" in provider:
                raise CycleManifestError(
                    "FINALITY_HAND_TYPED",
                    f"{provider_id}: latest_at_or_before takes finality from the capture "
                    "stage's finality record, not from the cycle manifest",
                )
            continue
        if needs and not has:
            raise CycleManifestError(
                "FINALITY_EVIDENCE_REQUIRED",
                f"{provider_id} needs a finality-evidence file in the cycle manifest",
            )
        if has and not needs:
            raise CycleManifestError(
                "FINALITY_EVIDENCE_NOT_ALLOWED",
                f"{provider_id} finality evidence is "
                f"{provider['finality_source'].lower()}, not a cycle-manifest file",
            )
        if needs and "finalized_through" not in provider:
            raise CycleManifestError(
                "FINALIZED_THROUGH_REQUIRED",
                f"{provider_id} needs a declared finalized_through date",
            )
        if not needs and "finalized_through" in provider:
            raise CycleManifestError(
                "FINALIZED_THROUGH_NOT_ALLOWED",
                f"{provider_id} finality is its generation manifest; the date is derived",
            )
    for what, ref in _refs(manifest):
        _relative_parts(ref["relative"], what)


def _refs(manifest: Mapping[str, Any]) -> list[tuple[str, Mapping[str, str]]]:
    found: list[tuple[str, Mapping[str, str]]] = [("scratch", manifest["scratch"])]
    for provider_id, provider in manifest["providers"].items():
        found.append((f"{provider_id}.root", provider["root"]))
        if "finality_evidence" in provider:
            found.append(
                (
                    f"{provider_id}.finality_evidence",
                    provider["finality_evidence"]["path"],
                )
            )
    found.append(("strategy_evidence", manifest["strategy_evidence"]["path"]))
    if "epoch_admission_policy" in manifest:
        found.append(
            ("epoch_admission_policy", manifest["epoch_admission_policy"]["path"])
        )
    for name, pin in manifest.get("cost_inputs", {}).items():
        found.append((f"cost_inputs.{name}", pin["path"]))
    for name, ref in manifest.get("public_bundles", {}).items():
        found.append((f"public_bundles.{name}", ref))
    return found


def parse_roots(items: Sequence[str], roots_file: Path | None) -> dict[str, Path]:
    raw: dict[str, str] = {}
    if roots_file is not None:
        loaded = _read_json(roots_file)
        if not isinstance(loaded, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in loaded.items()
        ):
            raise CycleManifestError(
                "ROOTS", "roots file must be a JSON object of key -> directory"
            )
        raw.update(loaded)
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not value:
            raise CycleManifestError("ROOTS", f"--root expects KEY=DIR, got {item!r}")
        if key in raw and raw[key] != value:
            raise CycleManifestError(
                "ROOTS", f"root key {key!r} is bound to two directories"
            )
        raw[key] = value
    roots: dict[str, Path] = {}
    for key, value in raw.items():
        if not _ROOT_KEY.match(key):
            raise CycleManifestError("ROOTS", f"root key {key!r} is not a valid key")
        base = Path(value)
        if not base.is_absolute() or not base.is_dir():
            raise CycleManifestError(
                "ROOT_MISSING", f"root {key!r} is not an existing absolute directory"
            )
        roots[key] = base.resolve()
    return roots


# reparse tags of a symlink and of a junction (mount point); other reparse points (OneDrive cloud
# placeholders, for one) are ordinary files for this purpose
_LINK_REPARSE_TAGS = (0xA000000C, 0xA0000003)


def _is_link_tag(path: Path) -> bool:
    try:
        return getattr(path.lstat(), "st_reparse_tag", 0) in _LINK_REPARSE_TAGS
    except OSError:
        return False


def link_like(path: Path) -> bool:
    """A symlink, or on Windows a junction: a path whose spelling does not say where its bytes are."""

    return path.is_symlink() or (os.name == "nt" and _is_link_tag(path))


def refuse_links(base: Path, parts: Sequence[str], what: str) -> None:
    """No component below ``base`` is a symlink or junction."""

    current = base
    for part in parts:
        current = current / part
        if link_like(current):
            raise CycleManifestError(
                "PATH_ESCAPES_ROOT",
                f"{what}: {part!r} is a symlink or junction, not a plain path under its root",
            )


def _resolve_ref(ref: Mapping[str, str], roots: Mapping[str, Path], what: str) -> Path:
    key = ref["root_key"]
    if key not in roots:
        raise CycleManifestError(
            "UNKNOWN_ROOT", f"{what}: root key {key!r} is not bound by the run"
        )
    base = roots[key]
    parts = _relative_parts(ref["relative"], what)
    refuse_links(base, parts, what)
    target = (base.joinpath(*parts)).resolve()
    if target != base and base not in target.parents:
        raise CycleManifestError(
            "PATH_ESCAPES_ROOT", f"{what}: {ref['relative']!r} leaves root {key!r}"
        )
    return target


def _file(
    path: Path, sha256: str | None, size_bytes: int | None, what: str
) -> dict[str, Any]:
    """Bytes of a declared file; ``sha256=None`` records the hash instead of checking a pin."""

    if not path.is_file():
        raise CycleManifestError("MISSING", f"{what}: no file at the declared path")
    data = path.read_bytes()
    actual = _sha256(data)
    if sha256 is not None and actual != sha256:
        raise CycleManifestError(
            "HASH_MISMATCH",
            f"{what}: bytes hash to {actual[:12]}, pinned {sha256[:12]}",
        )
    if size_bytes is not None and len(data) != size_bytes:
        raise CycleManifestError(
            "SIZE_MISMATCH", f"{what}: {len(data)} bytes, pinned {size_bytes}"
        )
    return {"path": path.as_posix(), "sha256": actual, "size_bytes": len(data)}


def _pin(
    pin: Mapping[str, Any], roots: Mapping[str, Path], what: str
) -> dict[str, Any]:
    return _file(
        _resolve_ref(pin["path"], roots, what),
        pin["sha256"],
        pin.get("size_bytes"),
        what,
    )


def _coverage_required(provider: Mapping[str, Any]) -> bool:
    """A provider's data must reach the cutoff unless it is finite or declared not to."""

    if provider["qualification"] == "FINITE_STATIC":
        return False
    return bool(provider.get("cutoff_coverage", "REQUIRED") == "REQUIRED")


def _generation_facts(directory: Path) -> dict[str, Any]:
    """The few manifest fields selection and the coverage guard read (value-free)."""

    declared = _read_json(directory / "generation.json")
    if not isinstance(declared, dict):
        raise CycleManifestError(
            "GENERATION_INVALID",
            f"{directory.name[:12]}: generation.json is not an object",
        )
    coverage = declared.get("coverage")
    end = coverage.get("observed_end") if isinstance(coverage, dict) else None
    as_of = declared.get("as_of_date")
    return {
        "verified": declared.get("verification") == "VERIFIED",
        "as_of": as_of if isinstance(as_of, str) else None,
        "observed_end": end if isinstance(end, str) else None,
    }


FINALITY_RECORD_VERSION = "qe-capture-finality/1"
_FINALITY_RECORD_KEYS = {
    "evidence",
    "finalized_through",
    "generation_id",
    "provider_id",
    "schema_version",
}


def finality_record_path(root: Path, generation_id: str) -> Path:
    """Where a capture stage leaves the finality record of a generation (beside, not inside, it)."""

    return root / "finality" / f"{generation_id}.json"


def _read_finality_record(
    what: str, root: Path, provider_id: str, generation_id: str
) -> tuple[str, dict[str, Any]]:
    """The date a capture stage declared final and the hash-checked evidence file it names."""

    refuse_links(root, ["finality", f"{generation_id}.json"], what)
    path = finality_record_path(root, generation_id)
    if not path.is_file():
        raise CycleManifestError(
            "FINALITY_RECORD_MISSING",
            f"{what}: no finality record for generation {generation_id[:12]}",
        )
    record = _read_json(path)
    evidence = record.get("evidence") if isinstance(record, dict) else None
    if (
        not isinstance(record, dict)
        or set(record) != _FINALITY_RECORD_KEYS
        or record["schema_version"] != FINALITY_RECORD_VERSION
        or not isinstance(evidence, dict)
        or set(evidence) != {"relative", "sha256", "size_bytes"}
    ):
        raise CycleManifestError(
            "FINALITY_RECORD_INVALID", f"{what}: finality record shape differs"
        )
    if record["provider_id"] != provider_id or record["generation_id"] != generation_id:
        raise CycleManifestError(
            "FINALITY_RECORD_INVALID",
            f"{what}: finality record names another provider or generation",
        )
    _day(record["finalized_through"], f"{what}.finalized_through")
    parts = _relative_parts(evidence["relative"], f"{what}.finality evidence")
    refuse_links(root, parts, f"{what} finality evidence")
    pin = _file(
        root.joinpath(*parts),
        evidence["sha256"],
        evidence["size_bytes"],
        f"{what} finality evidence",
    )
    return record["finalized_through"], pin


def write_finality_record(
    root: Path,
    provider_id: str,
    generation_id: str,
    finalized_through: str,
    evidence_relative: str,
) -> Path:
    """Capture stages call this once the generation exists: create-only, hashes the evidence file."""

    _day(finalized_through, "finalized_through")
    parts = _relative_parts(evidence_relative, "finality evidence")
    refuse_links(root, parts, "finality evidence")
    data = root.joinpath(*parts).read_bytes()
    record = {
        "schema_version": FINALITY_RECORD_VERSION,
        "provider_id": provider_id,
        "generation_id": generation_id,
        "finalized_through": finalized_through,
        "evidence": {
            "relative": evidence_relative,
            "sha256": _sha256(data),
            "size_bytes": len(data),
        },
    }
    path = finality_record_path(root, generation_id)
    _write_create_only(path, dumps(record))
    return path


def _select_latest(
    what: str,
    provider: Mapping[str, Any],
    generations: Path,
    cutoff: str,
    evaluated_on: str,
    record_of: Mapping[str, Any] | None = None,
    allow_older_on_bad_newest: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Newest verified generation that covers the cutoff and was captured by ``evaluated_on``.

    A generation is eligible when it is VERIFIED, was captured on or before ``evaluated_on``
    (a capture is usually dated after the cutoff, so the cutoff itself cannot bound it) and,
    when the provider must reach the cutoff, its observed coverage ends on or after the cutoff.
    The newest ``as_of_date`` wins; a tie is a refusal. Every candidate and its verdict is
    recorded in the resolved cycle, so the choice is bound into everything built on it.

    A newer generation whose finality record is missing or unusable is never skipped silently in
    favour of an older one: that is a refusal (``FINALITY_RECORD_BAD``) unless
    ``allow_older_on_bad_newest`` is set, in which case the skip stays visible in the candidates.
    """

    required = _coverage_required(provider)
    rows: list[dict[str, Any]] = []
    bad_record: list[tuple[str, str, str]] = []  # (as_of, generation id, error)
    for path in sorted(p for p in generations.iterdir() if p.is_dir()):
        facts = _generation_facts(path)
        if not facts["verified"]:
            verdict = "REJECTED_NOT_VERIFIED"
        elif facts["as_of"] is None or facts["as_of"] > evaluated_on:
            verdict = "REJECTED_AS_OF_AFTER_EVALUATION"
        elif required and (
            facts["observed_end"] is None or facts["observed_end"] < cutoff
        ):
            verdict = "REJECTED_COVERAGE_BEFORE_CUTOFF"
        else:
            verdict = "ELIGIBLE"
            if record_of is not None:
                try:
                    final, _pin_unused = _read_finality_record(
                        what, record_of["root"], record_of["provider_id"], path.name
                    )
                except CycleManifestError as exc:
                    verdict = "REJECTED_NO_FINALITY_RECORD"
                    bad_record.append((facts["as_of"], path.name, f"{exc.code}: {exc}"))
                else:
                    if required and final < cutoff:
                        verdict = "REJECTED_FINALITY_BEFORE_CUTOFF"
        rows.append(
            {
                "generation_id": path.name,
                "as_of_date": facts["as_of"],
                "observed_end": facts["observed_end"],
                "verdict": verdict,
            }
        )
    eligible = [row for row in rows if row["verdict"] == "ELIGIBLE"]
    if not eligible:
        shown = ", ".join(f"{r['generation_id'][:12]}={r['verdict']}" for r in rows)
        raise CycleManifestError(
            "NO_ELIGIBLE_GENERATION",
            f"{what}: no verified generation covers cutoff {cutoff} captured by "
            f"{evaluated_on} ({shown or 'none under its root'})",
        )
    newest = max(row["as_of_date"] for row in eligible)
    best = [row for row in eligible if row["as_of_date"] == newest]
    if len(best) > 1:
        shown = ", ".join(row["generation_id"][:12] for row in best)
        raise CycleManifestError(
            "AMBIGUOUS_GENERATION",
            f"{what}: {len(best)} eligible generations share as_of {newest} ({shown})",
        )
    newer_bad = [b for b in bad_record if b[0] > newest]
    if newer_bad and not allow_older_on_bad_newest:
        as_of, generation_id, error = max(newer_bad)
        raise CycleManifestError(
            "FINALITY_RECORD_BAD",
            f"{what}: the newest generation {generation_id[:12]} (as_of {as_of}) has no usable "
            f"finality record ({error}); refusing to fall back to the older "
            f"{best[0]['generation_id'][:12]} (as_of {newest}). Fix the record, or pass "
            "--allow-older-on-bad-newest to accept the older generation on purpose",
        )
    for row in rows:
        if row is best[0]:
            row["verdict"] = "SELECTED"
    return best[0]["generation_id"], {
        "rule": "NEWEST_VERIFIED_COVERING_CUTOFF_CAPTURED_BY_EVALUATION",
        "cutoff": cutoff,
        "evaluated_on": evaluated_on,
        "coverage_required": required,
        "candidates": rows,
    }


def latest_generation_id(
    provider_id: str,
    provider: Mapping[str, Any],
    generations: Path,
    cutoff: str,
    evaluated_on: str,
) -> str:
    """The generation ``latest_at_or_before`` will take, before its finality record is written."""

    return _select_latest(provider_id, provider, generations, cutoff, evaluated_on)[0]


def _check_cutoff_coverage(
    what: str,
    provider: Mapping[str, Any],
    declared: Mapping[str, Any],
    cutoff: str,
    finalized: str | None,
) -> None:
    """Refuse a provider whose data, or whose declared finality, stops before the cutoff."""

    if not _coverage_required(provider):
        return
    coverage = declared.get("coverage")
    end = coverage.get("observed_end") if isinstance(coverage, dict) else None
    if not isinstance(end, str) or end < cutoff:
        raise CycleManifestError(
            "COVERAGE_BEFORE_CUTOFF",
            f"{what}: observed coverage ends {end}, before the cutoff {cutoff}",
        )
    if finalized is not None and finalized < cutoff:
        raise CycleManifestError(
            "FINALITY_BEFORE_CUTOFF",
            f"{what}: finalized_through {finalized} is before the cutoff {cutoff}",
        )


def provider_generation(
    provider_id: str,
    provider: Mapping[str, Any],
    roots: Mapping[str, Path],
    cutoff: str,
    evaluated_on: str,
    allow_older_on_bad_newest: bool = False,
) -> dict[str, Any]:
    what = provider_id
    root = _resolve_ref(provider["root"], roots, f"{what}.root")
    generations = root / "generations"
    if not generations.is_dir():
        raise CycleManifestError(
            "MISSING", f"{what}: no generations directory under its root"
        )
    chosen = provider["generation"]
    selection: dict[str, Any] | None = None
    late = chosen["mode"] == "latest_at_or_before"
    if late:
        generation_id, selection = _select_latest(
            what,
            provider,
            generations,
            cutoff,
            evaluated_on,
            {"root": root, "provider_id": provider_id}
            if provider["finality_source"] != GENERATION_MANIFEST
            else None,
            allow_older_on_bad_newest,
        )
        directory = generations / generation_id
    elif chosen["mode"] == "explicit":
        generation_id = chosen["generation_id"]
        directory = generations / generation_id
        if not directory.is_dir():
            raise CycleManifestError(
                "MISSING",
                f"{what}: generation {generation_id[:12]} is not under its root",
            )
    else:
        candidates = sorted(p.name for p in generations.iterdir() if p.is_dir())
        if not candidates:
            raise CycleManifestError("MISSING", f"{what}: no generation under its root")
        if len(candidates) > 1:
            shown = ", ".join(name[:12] for name in candidates)
            raise CycleManifestError(
                "AMBIGUOUS_GENERATION",
                f"{what}: {len(candidates)} generations under one root ({shown})",
            )
        generation_id = candidates[0]
        directory = generations / generation_id
    # a generation directory or manifest that is a symlink or junction leaving the provider root
    # is not under it, whatever its spelling says
    refuse_links(root, ["generations", generation_id, "generation.json"], what)
    if (
        directory.resolve() != root / "generations" / generation_id
        or (directory / "generation.json").resolve().parent != directory.resolve()
    ):
        raise CycleManifestError(
            "PATH_ESCAPES_ROOT",
            f"{what}: generation {generation_id[:12]} resolves outside its root",
        )
    manifest = _file(
        directory / "generation.json",
        provider.get("manifest_sha256"),
        None,
        f"{what} generation manifest",
    )
    declared = _read_json(Path(manifest["path"]))
    if (
        not isinstance(declared, dict)
        or declared.get("generation_id", generation_id) != generation_id
    ):
        raise CycleManifestError(
            "ID_MISMATCH",
            f"{what}: generation.json names another generation than its directory",
        )
    source = provider["finality_source"]
    finalized = provider.get("finalized_through")
    if source == GENERATION_MANIFEST:
        evidence: dict[str, Any] | None = dict(manifest)
    elif late:
        finalized, evidence = _read_finality_record(
            what, root, provider_id, generation_id
        )
    else:
        evidence = _pin(
            provider["finality_evidence"], roots, f"{what} finality evidence"
        )
    _check_cutoff_coverage(what, provider, declared, cutoff, finalized)
    row: dict[str, Any] = {
        "qualification": provider["qualification"],
        "finalized_through": finalized,
        "root": root.as_posix(),
        "generation_id": generation_id,
        "generation_dir": directory.as_posix(),
        "manifest_path": manifest["path"],
        "manifest_sha256": manifest["sha256"],
        "manifest_size_bytes": manifest["size_bytes"],
        "finality_source": source,
        "finality_evidence": evidence,
    }
    if (
        selection is not None
    ):  # only the late-binding mode adds a key: other output is unchanged
        row["selection"] = selection
    return row


def resolve(
    manifest_bytes: bytes,
    roots: Mapping[str, Path],
    manifest_sha256: str | None = None,
    allow_older_on_bad_newest: bool = False,
) -> dict[str, Any]:
    digest = _sha256(manifest_bytes)
    if manifest_sha256 is not None and manifest_sha256 != digest:
        raise CycleManifestError(
            "HASH_MISMATCH",
            f"cycle manifest hashes to {digest[:12]}, pinned {manifest_sha256[:12]}",
        )
    manifest = json.loads(manifest_bytes)
    validate_static(manifest)
    out: dict[str, Any] = {
        "schema_version": RESOLVED_VERSION,
        "cycle_id": manifest["cycle_id"],
        "cutoff": manifest["cutoff"],
        "evaluated_on": manifest["evaluated_on"],
        "captured_at_utc": normalize_capture_timestamp(
            manifest["captured_at_utc"], "captured_at_utc"
        ),
        "cycle_manifest_sha256": digest,
        "predecessor": manifest["predecessor"],
        "roots": {key: path.as_posix() for key, path in sorted(roots.items())},
        "scratch": _resolve_ref(manifest["scratch"], roots, "scratch").as_posix(),
        "providers": {
            provider_id: provider_generation(
                provider_id,
                provider,
                roots,
                manifest["cutoff"],
                manifest["evaluated_on"],
                allow_older_on_bad_newest,
            )
            for provider_id, provider in sorted(manifest["providers"].items())
        },
        "strategy_evidence": _pin(
            manifest["strategy_evidence"], roots, "strategy evidence"
        ),
        "cost_inputs": {
            name: _pin(pin, roots, f"cost input {name}")
            for name, pin in sorted(manifest.get("cost_inputs", {}).items())
        },
        "public_bundles": {},
    }
    cutoff_check = check_declared_cutoff(manifest)
    if (
        cutoff_check is not None
    ):  # legacy manifests add no key: their output stays byte-identical
        out["cutoff_check"] = cutoff_check
    if "epoch_admission_policy" in manifest:
        out["epoch_admission_policy"] = _pin(
            manifest["epoch_admission_policy"], roots, "epoch admission policy"
        )
    for name, ref in sorted(manifest.get("public_bundles", {}).items()):
        bundle = _resolve_ref(ref, roots, f"public bundle {name}")
        if not bundle.is_dir():
            raise CycleManifestError(
                "MISSING", f"public bundle {name}: no directory at the declared path"
            )
        out["public_bundles"][name] = bundle.as_posix()
    return out


def ids(resolved: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "cycle_id": resolved["cycle_id"],
        "cutoff": resolved["cutoff"],
        "evaluated_on": resolved["evaluated_on"],
        "cycle_manifest_sha256": resolved["cycle_manifest_sha256"],
        "providers": {k: v["generation_id"] for k, v in resolved["providers"].items()},
    }


def _write_create_only(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("xb") as handle:
            handle.write(data)
    except FileExistsError as exc:
        raise CycleManifestError(
            "OUTPUT_EXISTS", f"{path} already exists; outputs are create-only"
        ) from exc


def dumps(value: Any) -> bytes:
    return (json.dumps(value, indent=1, sort_keys=True) + "\n").encode("utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "resolve", "print-ids"):
        command = commands.add_parser(name)
        command.add_argument("--manifest", type=Path, required=True)
        command.add_argument(
            "--manifest-sha256", help="refuse a manifest whose bytes hash differently"
        )
        command.add_argument("--root", action="append", default=[], metavar="KEY=DIR")
        command.add_argument("--roots-file", type=Path)
    commands.choices["resolve"].add_argument(
        "--out", type=Path, help="create-only; stdout when absent"
    )
    for name in ("validate", "resolve"):
        commands.choices[name].add_argument(
            "--allow-older-on-bad-newest",
            action="store_true",
            help="late mode: accept an older generation when the newest has no usable finality record",
        )
    write = commands.add_parser(
        "write-finality",
        help="a capture stage records the finality of the generation it just created",
    )
    write.add_argument("--provider-root", type=Path, required=True)
    write.add_argument("--provider-id", required=True)
    write.add_argument("--generation-id", required=True)
    write.add_argument("--finalized-through", required=True)
    write.add_argument(
        "--evidence", required=True, help="path of the evidence file under the root"
    )
    args = parser.parse_args(argv)
    if args.command == "write-finality":
        try:
            path = write_finality_record(
                args.provider_root.resolve(),
                args.provider_id,
                args.generation_id,
                args.finalized_through,
                args.evidence,
            )
        except (CycleManifestError, OSError) as exc:
            print(f"release-cycle-manifest: FAIL: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"finality_record": path.as_posix()}))
        return 0
    try:
        data = args.manifest.read_bytes()
        roots = parse_roots(args.root, args.roots_file)
        if args.command == "validate" and not roots:
            if args.manifest_sha256 and _sha256(data) != args.manifest_sha256:
                raise CycleManifestError(
                    "HASH_MISMATCH", "cycle manifest differs from its pin"
                )
            validate_static(json.loads(data))
            _note_legacy(json.loads(data))
            print(
                "release-cycle-manifest: static checks OK (no roots given; files not checked)"
            )
            return 0
        resolved = resolve(
            data,
            roots,
            args.manifest_sha256,
            getattr(args, "allow_older_on_bad_newest", False),
        )
        _note_legacy(resolved)
        schema_problem = _resolved_errors(resolved)
        if schema_problem:
            raise CycleManifestError("RESOLVED_SHAPE", schema_problem)
        if args.command == "validate":
            print(
                f"release-cycle-manifest: OK ({len(resolved['providers'])} providers verified)"
            )
        elif args.command == "print-ids":
            print(json.dumps(ids(resolved), sort_keys=True))
        elif args.out is not None:
            _write_create_only(args.out, dumps(resolved))
            print(
                json.dumps(
                    {
                        "resolved_cycle": args.out.as_posix(),
                        "sha256": _sha256(dumps(resolved)),
                    }
                )
            )
        else:
            sys.stdout.write(dumps(resolved).decode("utf-8"))
        return 0
    except CycleManifestError as exc:
        print(f"release-cycle-manifest: FAIL: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"release-cycle-manifest: FAIL: INPUT: {exc}", file=sys.stderr)
        return 1


def _note_legacy(document: Mapping[str, Any]) -> None:
    if "cutoff_check" not in document and "refresh_started_at_utc" not in document:
        print(
            f"release-cycle-manifest: NOTE: cutoff check {CUTOFF_LEGACY} "
            "(no refresh_started_at_utc declared)",
            file=sys.stderr,
        )


def _resolved_errors(resolved: Mapping[str, Any]) -> str:
    import jsonschema

    validator = jsonschema.Draft202012Validator(_read_json(RESOLVED_SCHEMA))
    return "; ".join(sorted(e.message for e in validator.iter_errors(resolved))[:4])


if __name__ == "__main__":
    raise SystemExit(main())
