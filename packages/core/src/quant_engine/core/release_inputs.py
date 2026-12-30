"""Cutoff-dependent release inputs that live outside Git.

Some tracked files carry one period's data (the expected baseline declares its cutoff, the
governed capital/HWM/sleeve inputs are dated results). While they are tracked, every new
cutoff changes the git tree, so the code identity moves and the data-only gate profile
(:mod:`quant_engine.core.gate_profile`) always falls back to the full gates.

A *release-inputs root* is a directory outside the repository holding those files at their
repo-relative paths, plus one manifest ``release-inputs.manifest.json`` that names every file
with its sha256 and size and the cutoff the set is for. The manifest's own sha256 is the pin:
the run configuration carries it, so the release identity names the exact bytes. Nothing here
hardcodes a path or an id; the root comes from configuration.

:func:`load_release_inputs` fails closed. A missing root or manifest, a manifest whose digest
differs from the pin, an entry that is missing, changed, resized, escapes the root or is a
symlink, and a manifest that lists a path outside the registry, all raise
:class:`ReleaseInputsError`. Every entry is verified at load, never lazily, so a run cannot
start on a half-verified set.

Git keeps only synthetic fixtures. The registry below classifies the tracked paths: which
leave Git (``RELEASE_INPUT``), which stay because they are policy or code that the tool
identity must cover (``POLICY``), and which embed the cutoff but are read by code from a
fixed repo path, so moving them needs a code change (``CODE_BOUND``).
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Final, Mapping, Sequence

from .contracts import canonical_json_bytes

MANIFEST_NAME: Final = "release-inputs.manifest.json"
MANIFEST_KIND: Final = "quant-engine-release-inputs-manifest"
SCHEMA_VERSION: Final = 1

RELEASE_INPUT: Final = "release-input"
POLICY: Final = "policy"
CODE_BOUND: Final = "code-bound"

# (pattern, disposition). First match wins. Patterns are repo-relative, ``/``-separated;
# ``fnmatch`` ``*`` also crosses ``/``, so ``dir/*`` covers a whole subtree.
REGISTRY: Final[tuple[tuple[str, str], ...]] = (
    ("acceptance/expected-baseline*.json", RELEASE_INPUT),
    ("acceptance/baselines/*", RELEASE_INPUT),
    ("ops/mvp2-release/inputs/*", RELEASE_INPUT),
    ("contracts/portfolio-financial-mvp-source-v1.json", CODE_BOUND),
    ("contracts/portfolio-hwm-policy-*.json", CODE_BOUND),
    ("contracts/strategy-return-sources-v1.json", CODE_BOUND),
    ("generated/financial-mvp/*", CODE_BOUND),
    ("provenance/*", CODE_BOUND),
    ("ops/mvp2-release/scripts/*", CODE_BOUND),
    ("ops/preserved-scripts/*", CODE_BOUND),
    ("contracts/*", POLICY),
    (".github/gitleaks-suppressions.json", POLICY),
)

# Release-input patterns that embed one cutoff's data (dated results, pins of dated files). A root
# built for a new cutoff may not carry one of these over unreplaced without saying so
# (``tools/release_inputs.py new-cutoff``). The other release inputs (historical baselines, the
# strategy-basis declaration: undated basis rulings, no cutoff or as-of date) are not cutoff-bound.
CUTOFF_DEPENDENT: Final[tuple[str, ...]] = (
    "acceptance/expected-baseline.json",
    "ops/mvp2-release/inputs/base-spec/*",
    "ops/mvp2-release/inputs/baseline/*",
    "ops/mvp2-release/inputs/capital/*",
    "ops/mvp2-release/inputs/current-epoch-crosswalk.json",
    "ops/mvp2-release/inputs/hwm/*",
    "ops/mvp2-release/inputs/implementation/*",
    "ops/mvp2-release/inputs/receipts/*",
    "ops/mvp2-release/inputs/seeds/*",
    "ops/mvp2-release/inputs/sleeves/disclosure-inputs.json",
    "ops/mvp2-release/inputs/sleeves/nested-strategy-tag-map.json",
    "ops/mvp2-release/inputs/sleeves/quantbase/*",
    "ops/mvp2-release/inputs/sleeves/sleeve-declared-inputs.json",
    "ops/mvp2-release/inputs/sleeves/sleeve-policy-manifest.json",
    "ops/mvp2-release/inputs/sleeves/timestamp-delta-result.txt",
)


class ReleaseInputsError(ValueError):
    """The release inputs are missing, unpinned, tampered or outside the registry."""


# Inputs with no daily series: nothing in their bytes shows how far they reach (a trade history's last
# row may legitimately be months before the cutoff), so no reader can tell a fresh file from a stale one.
# Each is sealed into a root only with a pinned capture proof, and the proof's capture date (UTC) must be at
# least this many days after the cutoff: the vendor publishes a trade after the trade date, so a capture taken
# sooner can omit trades dated on or before the cutoff.  Release D's VTMA files were confirmed one day after
# its cutoff and lacked two trades of the days before; one of them (11:00Z) was still unpublished 54 hours
# later, so a trade at that hour on the cutoff day needs a capture after cutoff+2 17:00Z: the first whole UTC
# day that clears it is cutoff+3.  LIMIT: three days is a lower bound from that one observation, not a
# measured maximum (raise it when a longer delay is observed), and the proof is self-attested.
_IMPLEMENTATION_INPUTS: Final = "ops/mvp2-release/inputs/implementation"
CAPTURE_PROOF_LAG_DAYS: Final[Mapping[str, int]] = {
    f"{_IMPLEMENTATION_INPUTS}/grizzly-signals.csv": 3,
    f"{_IMPLEMENTATION_INPUTS}/grizzly-blended-history.csv": 3,
}
# A series that closed has no trades after its last day, so its lag runs from that day, not from every
# later cutoff (the vendor may no longer serve it).  The date is the capture contract's `ends_on`.
CAPTURE_PROOF_SERIES_ENDED: Final[Mapping[str, date]] = dict.fromkeys(
    CAPTURE_PROOF_LAG_DAYS, date(2026, 12, 4)
)
CAPTURE_PROOF_SCHEMA: Final = "release-input-capture-proof/1"
CAPTURE_PROOF_METHODS: Final = frozenset({"FRESH_CAPTURE", "NO_CHANGE_CONFIRMATION"})


def capture_proof_entry(entry: str) -> str:
    """The release-input path under which the proof of ``entry`` is pinned in the root."""

    return (
        f"{_IMPLEMENTATION_INPUTS}/capture-proofs/{entry.rsplit('/', 1)[-1]}.proof.json"
    )


def check_capture_proof(
    entry: str, entry_sha256: str, proof: bytes, cutoff: str
) -> None:
    """Refuse a root that seals ``entry`` without a proof of a capture taken after the cutoff.

    The proof is a JSON object ``{schema, entry, sha256, captured_at_utc, method, source}``.  Its
    ``sha256`` must equal the sealed bytes of the entry (a ``NO_CHANGE_CONFIRMATION`` is a fresh capture
    whose bytes equal the carried file's) and its capture date (UTC) must be at least the entry's lag in
    :data:`CAPTURE_PROOF_LAG_DAYS` days after ``cutoff``.

    Rule: this runs only while ``tools/release_inputs.py`` builds a root (``add``, ``new-cutoff``), never in
    :func:`load_release_inputs`.  The manifest carries no marker that tells a root sealed before the gate
    (releases D and E) from a new one, so a load-side check would refuse those roots or need an operator-typed
    legacy flag.  A root assembled outside that tool is outside the gate.
    """

    lag = CAPTURE_PROOF_LAG_DAYS.get(entry)
    if lag is None:
        raise ReleaseInputsError(f"{entry} takes no capture proof")
    try:
        body = json.loads(proof.decode("utf-8"))
        cutoff_day = date.fromisoformat(cutoff)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ReleaseInputsError(f"{entry}: the capture proof is not JSON") from exc
    expected = {
        "schema",
        "entry",
        "sha256",
        "captured_at_utc",
        "method",
        "source",
    }
    if (
        not isinstance(body, dict)
        or set(body) != expected
        or body["schema"] != CAPTURE_PROOF_SCHEMA
        or body["entry"] != entry
        or body["method"] not in CAPTURE_PROOF_METHODS
        or not isinstance(body["source"], str)
        or not body["source"].strip()
    ):
        raise ReleaseInputsError(f"{entry}: the capture proof is malformed")
    if body["sha256"] != entry_sha256:
        raise ReleaseInputsError(
            f"{entry}: the capture proof names other bytes than the file sealed into the root"
        )
    try:
        stamp = datetime.fromisoformat(
            str(body["captured_at_utc"]).replace("Z", "+00:00")
        )
        if stamp.tzinfo is None:
            raise ValueError("no offset")
    except ValueError as exc:
        raise ReleaseInputsError(
            f"{entry}: the capture proof has no timezone-aware captured_at_utc"
        ) from exc
    ended = CAPTURE_PROOF_SERIES_ENDED.get(entry, cutoff_day)
    earliest = min(cutoff_day, ended) + timedelta(days=lag)
    if stamp.astimezone(timezone.utc).date() < earliest:
        raise ReleaseInputsError(
            f"{entry}: captured {stamp.astimezone(timezone.utc).isoformat()}, before {earliest} "
            f"(cutoff {cutoff} plus {lag} days of vendor publication lag): capture it again, "
            "the file may lack trades dated on or before the cutoff"
        )


def classify(path: str) -> str | None:
    """Disposition of a repo-relative path, or ``None`` when the registry does not name it."""

    for pattern, disposition in REGISTRY:
        if fnmatch.fnmatchcase(path, pattern):
            return disposition
    return None


def is_cutoff_dependent(path: str) -> bool:
    """A release input whose bytes are one cutoff's data (see :data:`CUTOFF_DEPENDENT`)."""

    return classify(path) == RELEASE_INPUT and any(
        fnmatch.fnmatchcase(path, pattern) for pattern in CUTOFF_DEPENDENT
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 22), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_relative(path: str) -> str:
    parts = path.split("/")
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or ":" in path
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise ReleaseInputsError(
            f"release input path is not a safe relative path: {path!r}"
        )
    return path


def _regular_file(root: Path, relative: str) -> Path:
    """``root/relative`` when it is a regular, non-symlink file with no symlinked parent."""

    current = root
    for part in relative.split("/"):
        current = current / part
        if current.is_symlink():
            raise ReleaseInputsError(f"release input {relative} crosses a symlink")
    if not current.is_file():
        raise ReleaseInputsError(f"release input {relative} is missing under {root}")
    return current


def _seal(body: Mapping[str, Any]) -> dict[str, Any]:
    clean = {key: value for key, value in body.items() if key != "self_sha256"}
    clean["self_sha256"] = hashlib.sha256(canonical_json_bytes(clean)).hexdigest()
    return clean


def build_manifest(
    root: Path, paths: Sequence[str], *, cutoff: str
) -> tuple[Path, str]:
    """Write the manifest for ``paths`` (already under ``root``); return it and its sha256."""

    entries = []
    for relative in sorted(set(paths)):
        _safe_relative(relative)
        if classify(relative) != RELEASE_INPUT:
            raise ReleaseInputsError(
                f"{relative} is not a release input in the registry"
            )
        file = _regular_file(root, relative)
        entries.append(
            {
                "path": relative,
                "sha256": sha256_file(file),
                "size_bytes": file.stat().st_size,
            }
        )
    if not entries:
        raise ReleaseInputsError("a release-inputs manifest needs at least one entry")
    body = _seal(
        {
            "kind": MANIFEST_KIND,
            "schema_version": SCHEMA_VERSION,
            "cutoff": cutoff,
            "entries": entries,
        }
    )
    target = root / MANIFEST_NAME
    data = (json.dumps(body, indent=1, sort_keys=True) + "\n").encode("utf-8")
    target.write_bytes(data)
    return target, hashlib.sha256(data).hexdigest()


class ReleaseInputs:
    """A verified release-inputs set: every file hashed against the pinned manifest."""

    def __init__(
        self, root: Path, manifest_sha256: str, cutoff: str, entries: Mapping[str, str]
    ) -> None:
        self.root = root
        self.manifest_sha256 = manifest_sha256
        self.cutoff = cutoff
        self._entries = dict(entries)

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(sorted(self._entries))

    def sha256(self, relative: str) -> str:
        try:
            return self._entries[relative]
        except KeyError:
            raise ReleaseInputsError(
                f"release inputs do not include {relative}"
            ) from None

    def path(self, relative: str) -> Path:
        """The verified file for a repo-relative path (re-hashed: the bytes may have moved)."""

        expected = self.sha256(relative)
        file = _regular_file(self.root, relative)
        if sha256_file(file) != expected:
            raise ReleaseInputsError(
                f"release input {relative} changed after it was verified"
            )
        return file


def load_release_inputs(root: Path | str, manifest_sha256: str) -> ReleaseInputs:
    """Verify the whole set against the pinned manifest digest or raise."""

    base = Path(root)
    pin = str(manifest_sha256).lower()
    if len(pin) != 64 or any(char not in "0123456789abcdef" for char in pin):
        raise ReleaseInputsError("the release-inputs manifest pin is not a sha256")
    if not base.is_dir():
        raise ReleaseInputsError(f"release-inputs root is not a directory: {base}")
    manifest_file = _regular_file(base, MANIFEST_NAME)
    raw = manifest_file.read_bytes()
    if hashlib.sha256(raw).hexdigest() != pin:
        raise ReleaseInputsError(
            "release-inputs manifest differs from its pin (tampered, replaced or wrong set)"
        )
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReleaseInputsError("release-inputs manifest is not JSON") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("kind") != MANIFEST_KIND
        or manifest.get("schema_version") != SCHEMA_VERSION
    ):
        raise ReleaseInputsError(
            "release-inputs manifest kind or schema version differs"
        )
    body = {key: value for key, value in manifest.items() if key != "self_sha256"}
    if (
        manifest.get("self_sha256")
        != hashlib.sha256(canonical_json_bytes(body)).hexdigest()
    ):
        raise ReleaseInputsError(
            "release-inputs manifest digest does not match its body"
        )
    cutoff, rows = manifest.get("cutoff"), manifest.get("entries")
    if not isinstance(cutoff, str) or not cutoff:
        raise ReleaseInputsError("release-inputs manifest has no cutoff")
    if not isinstance(rows, list) or not rows:
        raise ReleaseInputsError("release-inputs manifest has no entries")
    entries: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"path", "sha256", "size_bytes"}:
            raise ReleaseInputsError("release-inputs manifest entry is malformed")
        relative = _safe_relative(str(row["path"]))
        if relative in entries:
            raise ReleaseInputsError(f"release-inputs manifest repeats {relative}")
        if classify(relative) != RELEASE_INPUT:
            raise ReleaseInputsError(
                f"{relative} is not a release input in the registry"
            )
        file = _regular_file(base, relative)
        if (
            file.stat().st_size != row["size_bytes"]
            or sha256_file(file) != row["sha256"]
        ):
            raise ReleaseInputsError(
                f"release input {relative} differs from the manifest (tampered or stale)"
            )
        entries[relative] = str(row["sha256"])
    # a release input present under the root but absent from the pinned manifest is bytes the pin
    # does not cover (stale, added or tampered): refuse, so the bare root is safe to read from
    for item in base.rglob("*"):
        if item.is_file() or item.is_symlink():
            relative = item.relative_to(base).as_posix()
            if (
                relative != MANIFEST_NAME
                and relative not in entries
                and classify(relative) == RELEASE_INPUT
            ):
                raise ReleaseInputsError(
                    f"release input {relative} is under the root but not in the pinned manifest"
                )
    return ReleaseInputs(base, pin, cutoff, entries)


ENV_ROOT: Final = "QE_RELEASE_INPUTS_ROOT"
ENV_PIN: Final = "QE_RELEASE_INPUTS_MANIFEST_SHA256"
_LOADED: dict[tuple[str, str], ReleaseInputs] = {}


def release_input_root(
    repo_root: Path, environ: Mapping[str, str] | None = None
) -> Path:
    """The directory holding the cutoff-dependent inputs at their repo-relative paths.

    With ``QE_RELEASE_INPUTS_ROOT`` and ``QE_RELEASE_INPUTS_MANIFEST_SHA256`` set, the pinned root
    (verified once per process; a bad pin or a tampered file raises, never falls back). Without
    them, ``repo_root``: a checkout that still tracks the files, or one where they are absent
    (callers then see the files missing and skip).
    """

    import os

    env = os.environ if environ is None else environ
    root, pin = env.get(ENV_ROOT), env.get(ENV_PIN)
    if not root and not pin:
        return repo_root
    if not root or not pin:
        raise ReleaseInputsError(f"set both {ENV_ROOT} and {ENV_PIN}, or neither")
    key = (root, pin)
    if key not in _LOADED:
        _LOADED[key] = load_release_inputs(root, pin)
    return _LOADED[key].root


def resolve_release_input(
    repo_root: Path,
    relative: str,
    *,
    root: Path | str | None = None,
    manifest_sha256: str | None = None,
    cutoff: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """The file for a release-input ``relative`` path, from the pinned root when one is configured.

    ``root`` and ``manifest_sha256`` (both or neither) win; otherwise ``QE_RELEASE_INPUTS_ROOT`` and
    its pin; otherwise the checkout (``repo_root``). A configured root never falls back to the
    checkout. A file that is absent raises :class:`ReleaseInputsError`: the removed tracked copy is
    never the source once the inputs live outside Git.
    """

    if classify(_safe_relative(relative)) != RELEASE_INPUT:
        raise ReleaseInputsError(f"{relative} is not a release input in the registry")
    if (root is None) != (manifest_sha256 is None):
        raise ReleaseInputsError(
            "give both the release-inputs root and its pin, or neither"
        )
    if root is not None and manifest_sha256 is not None:
        key = (str(root), str(manifest_sha256).lower())
        if key not in _LOADED:
            _LOADED[key] = load_release_inputs(root, manifest_sha256)
        loaded = _LOADED[key]
        if cutoff is not None and loaded.cutoff != cutoff:
            raise ReleaseInputsError(
                f"release inputs are for {loaded.cutoff}, this run is for {cutoff}"
            )
        return loaded.path(relative)
    base = release_input_root(repo_root, environ)
    if base != repo_root and cutoff is not None:
        cached = [v for v in _LOADED.values() if v.root == base]
        if cached and cached[0].cutoff != cutoff:
            raise ReleaseInputsError(
                f"release inputs are for {cached[0].cutoff}, this run is for {cutoff}"
            )
    target = base / relative
    if target.is_symlink() or not target.is_file():
        raise ReleaseInputsError(
            f"release input {relative} is missing under {base}: cutoff-dependent inputs live "
            "outside Git; configure the release-inputs root and its manifest pin"
        )
    return target
