"""release_world copy: whole-root rewrite in every spelling, leftover refusal, create-only (refs #418)."""

from __future__ import annotations

from datetime import date
import hashlib
import json
from pathlib import Path
import sys

import pytest

from quant_engine.core import (
    AdapterIdentity,
    CoverageClaim,
    CoverageStatus,
    GenerationManifest,
    SourceArtifact,
    VerificationStatus,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import release_world as tool  # noqa: E402


def _world(tmp_path: Path, name: str = "world-old") -> Path:
    world = tmp_path / name
    (world / "cm").mkdir(parents=True)
    (world / "in").mkdir()
    return world


def test_every_spelling_of_the_old_root_is_repointed(tmp_path: Path) -> None:
    old, new = _world(tmp_path), tmp_path / "world-new"
    forward = str(old).replace("\\", "/")
    escaped = str(old).replace("/", "\\").replace("\\", "\\\\")
    (old / "cm" / "seed.json").write_text(
        json.dumps({"a": forward + "/in/x"}) + "\n" + json.dumps({"b": str(old)}),
        encoding="utf-8",
    )
    (old / "cm" / "escaped.json").write_text(
        '{"p": "' + escaped + '\\in"}', encoding="utf-8"
    )
    result = tool.copy_world(old, new, ["cm", "in"])
    assert result["json_rewritten"] == 2
    for name in ("seed.json", "escaped.json"):
        assert "world-old" not in (new / "cm" / name).read_text(encoding="utf-8")
    assert "world-old" in (old / "cm" / "seed.json").read_text(encoding="utf-8")


def test_an_unknown_spelling_is_refused_and_leaves_no_world(tmp_path: Path) -> None:
    old, new = _world(tmp_path), tmp_path / "world-new"
    (old / "cm" / "odd.json").write_text(
        '{"p": "/c/elsewhere/world-old/in"}', encoding="utf-8"
    )
    with pytest.raises(tool.WorldError, match="still names the old world"):
        tool.copy_world(old, new, ["cm"])
    assert not new.exists()


def test_the_destination_is_create_only_and_missing_dirs_refuse(tmp_path: Path) -> None:
    old = _world(tmp_path)
    (tmp_path / "taken").mkdir()
    with pytest.raises(tool.WorldError, match="exists"):
        tool.plan(old, tmp_path / "taken", ["cm"])
    with pytest.raises(tool.WorldError, match="lacks"):
        tool.plan(old, tmp_path / "fresh", ["cm", "nope"])


def test_swaps_replace_a_bundle_and_keep_the_old_one_aside(tmp_path: Path) -> None:
    old, new = _world(tmp_path), tmp_path / "world-new"
    (old / "in" / "sector-d").mkdir()
    (old / "in" / "sector-d" / "f.csv").write_text("old")
    fresh = tmp_path / "fresh-sector"
    fresh.mkdir()
    (fresh / "f.csv").write_text("new")
    (fresh / "p.json").write_text(
        json.dumps({"p": str(old)})
    )  # swap content is not rewritten
    result = tool.copy_world(old, new, ["cm", "in"], [("in/sector-d", fresh)])
    assert result["swaps"] == 1
    assert (new / "in" / "sector-d" / "f.csv").read_text() == "new"
    assert (new / "in" / "sector-d.superseded" / "f.csv").read_text() == "old"
    assert "world-old" in (new / "in" / "sector-d" / "p.json").read_text()


def test_a_swap_outside_the_world_is_refused_and_leaves_no_world(
    tmp_path: Path,
) -> None:
    old, new = _world(tmp_path), tmp_path / "world-new"
    with pytest.raises(tool.WorldError, match="inside the world"):
        tool.copy_world(old, new, ["cm"], [("../escape", tmp_path)])
    assert not new.exists()


def _base_cm() -> dict[str, object]:
    native = {
        "ibkr": "SELECTED_SOURCE_ARTIFACT",
        "matrixport": "CYCLE_MANIFEST_NATIVE",
        "quantbase": "CYCLE_MANIFEST_NATIVE",
        "schwab": "CYCLE_MANIFEST_NATIVE",
    }
    providers: dict[str, object] = {}
    for name in (
        "alpaca",
        "fidelity",
        "ibkr",
        "matrixport",
        "portfolio123",
        "quantbase",
        "schwab",
    ):
        entry: dict[str, object] = {
            "root": {"root_key": "data", "relative": f"data-{name}"},
            "generation": {"mode": "single"},
            "manifest_sha256": "a" * 64,
            "finality_source": native.get(name, "GENERATION_MANIFEST"),
            "qualification": "FINITE_STATIC"
            if name == "fidelity"
            else "STAGED_COMPLETE",
        }
        if name in native:
            entry["finalized_through"] = "2026-01-02"
            entry["finality_evidence"] = {
                "path": {"root_key": "data", "relative": f"native/{name}.json"},
                "sha256": "d" * 64,
            }
        providers[name] = entry
    return {
        "schema_version": "qe-release-cycle-manifest/1",
        "cycle_id": "cycle-old",
        "cutoff": "2026-01-02",
        "evaluated_on": "2026-01-05",
        "captured_at_utc": "2026-01-04T10:00:00Z",
        "predecessor": {"release_id": "rel-old"},
        "scratch": {"root_key": "world", "relative": "c"},
        "providers": providers,
        "strategy_evidence": {
            "path": {"root_key": "world", "relative": "l0/s.json"},
            "sha256": "b" * 64,
        },
    }


def test_cycle_manifest_derivation_carries_everything_but_the_overrides() -> None:
    new = tool.derive_cycle_manifest(
        _base_cm(),
        cycle_id="cycle-new",
        predecessor="rel-new",
        generations={"alpaca": ("gen-9", "c" * 64)},
        roots={"alpaca": ("world", "dataAlpaca")},
    )
    alpha = new["providers"]["alpaca"]  # type: ignore[index]
    assert new["cycle_id"] == "cycle-new" and new["predecessor"] == {
        "release_id": "rel-new"
    }
    assert alpha["generation"] == {"mode": "explicit", "generation_id": "gen-9"}
    assert alpha["manifest_sha256"] == "c" * 64
    assert alpha["root"] == {"root_key": "world", "relative": "dataAlpaca"}
    assert new["cutoff"] == "2026-01-02" and _base_cm()["cycle_id"] == "cycle-old"


def test_cycle_manifest_derivation_refuses_an_unknown_provider_and_a_bad_result() -> (
    None
):
    with pytest.raises(tool.WorldError, match="no provider"):
        tool.derive_cycle_manifest(
            _base_cm(),
            cycle_id="x",
            predecessor="y",
            generations={"nope": ("g", "c" * 64)},
        )
    with pytest.raises(tool.WorldError, match="invalid"):
        tool.derive_cycle_manifest(
            _base_cm(),
            cycle_id="x",
            predecessor="y",
            generations={"alpaca": ("g", "not-a-sha")},
        )


def test_cycle_manifest_command_is_create_only(tmp_path: Path) -> None:
    src, out = tmp_path / "cm.json", tmp_path / "out" / "cm.json"
    src.write_text(json.dumps(_base_cm()))
    args = [
        "cycle-manifest",
        "--from",
        str(src),
        "--out",
        str(out),
        "--cycle-id",
        "n",
        "--predecessor",
        "p",
    ]
    assert tool.main(args) == 0
    assert tool.main(args) == 1


def test_a_world_local_provider_root_must_keep_the_real_leaf_name() -> None:
    with pytest.raises(tool.WorldError, match="ledger identity"):
        tool.derive_cycle_manifest(
            _base_cm(),
            cycle_id="x",
            predecessor="y",
            roots={"alpaca": ("world", "alpaca")},
        )


def test_a_sibling_world_with_the_same_prefix_is_not_rewritten(tmp_path: Path) -> None:
    old, new = _world(tmp_path, "world-B"), tmp_path / "world-X"
    sibling = tmp_path / "world-B2"
    forward, sib = (str(p).replace("\\", "/") for p in (old, sibling))
    escaped_sib = str(sibling).replace("/", "\\").replace("\\", "\\\\")
    (old / "cm" / "seed.json").write_text(
        json.dumps(
            {"own": forward + "/in/x", "sibling": sib + "/in/y", "esc": escaped_sib}
        ),
        encoding="utf-8",
    )
    tool.copy_world(old, new, ["cm"])
    out = json.loads((new / "cm" / "seed.json").read_text(encoding="utf-8"))
    assert out["own"] == str(new).replace("\\", "/") + "/in/x"
    assert out["sibling"] == sib + "/in/y"  # untouched, not "world-X2/in/y"
    assert out["esc"] == escaped_sib


def test_rewrite_text_matches_whole_path_segments_only() -> None:
    old, new = Path("/w/world-B"), Path("/w/world-X")
    assert tool.rewrite_text("/w/world-B/a /w/world-B2/a /w/world-B", old, new) == (
        "/w/world-X/a /w/world-B2/a /w/world-X"
    )
    assert tool.names_leaf("/w/world-B/a", "world-B")
    assert not tool.names_leaf("/w/world-B2/a", "world-B")


def test_rewrite_text_repoints_the_old_root_in_another_letter_case() -> None:
    # Windows paths are case-insensitive: a doc that spells the root in other case still names the old world
    old, new = Path("C:/w/world-B"), Path("C:/w/world-X")
    text = "C:/W/WORLD-b/a and c:/w/World-B and C:\\W\\world-b\\in"
    assert tool.rewrite_text(text, old, new) == (
        "C:/w/world-X/a and C:/w/world-X and C:\\w\\world-X\\in"
    )
    assert tool.names_leaf("see C:/w/WORLD-B/a", "world-B")
    assert not tool.names_leaf("see C:/w/WORLD-B2/a", "world-B")


def test_rewrite_text_repoints_a_root_followed_by_sentence_punctuation() -> None:
    old, new = Path("/w/world-B"), Path("/w/world-X")
    # a '.' that ends a sentence is not part of a longer name; '.json' and '.bak' are
    assert tool.rewrite_text("copied from /w/world-B. Then /w/world-B.", old, new) == (
        "copied from /w/world-X. Then /w/world-X."
    )
    assert tool.rewrite_text("/w/world-B.bak /w/world-B.json", old, new) == (
        "/w/world-B.bak /w/world-B.json"
    )
    assert tool.names_leaf("see world-B.", "world-B")
    assert not tool.names_leaf("see world-B.bak", "world-B")


def test_copy_rewrites_case_and_sentence_dot_spellings(
    tmp_path: Path,
) -> None:
    old, new = _world(tmp_path, "world-old"), tmp_path / "world-new"
    spelled = str(old).replace("\\", "/")
    drive_swapped = spelled[0].swapcase() + spelled[1:]
    (old / "cm" / "doc.json").write_text(
        json.dumps({"note": f"see {drive_swapped.upper()}/in. And {spelled}."}),
        encoding="utf-8",
    )
    tool.copy_world(old, new, ["cm"])
    assert (
        "world-old" not in (new / "cm" / "doc.json").read_text(encoding="utf-8").lower()
    )


def _placement(tmp_path: Path) -> tuple[Path, Path, list[str]]:
    """SYNTHETIC: a scratch IBKR generation, a real workspace without it, and the CLI arguments."""

    day, body = date(2026, 12, 18), b'{"transactions": []}'
    manifest = GenerationManifest.build(
        as_of_date=day,
        adapter=AdapterIdentity("synthetic", "1"),
        coverage=CoverageClaim(
            status=CoverageStatus.COMPLETE_WITHIN_DECLARED_BOUNDARY,
            boundary="synthetic",
            fact_types=("transactions",),
            observed_start=day,
            observed_end=day,
        ),
        artifacts=(
            SourceArtifact(
                artifact_id="normalized/ibkr-catalog.json",
                schema_name="synthetic",
                schema_version="1",
                sha256=hashlib.sha256(body).hexdigest(),
                size_bytes=len(body),
                as_of_date=day,
            ),
        ),
        verification=VerificationStatus.VERIFIED,
    )
    source = tmp_path / "world/dataIBKR/generations" / manifest.generation_id
    source.mkdir(parents=True)
    (source / "generation.json").write_bytes(manifest.to_json_bytes())
    (source / "ibkr-catalog.json").write_bytes(body)
    root = tmp_path / "real/dataIBKR"
    root.mkdir(parents=True)
    (root / "CURRENT.json").write_text('{"generation_id": "older"}')
    row = {
        "generation_dir": str(source),
        "generation_id": manifest.generation_id,
        "manifest_sha256": hashlib.sha256(manifest.to_json_bytes()).hexdigest(),
    }
    resolved = tmp_path / "resolved-cycle.json"
    resolved.write_text(json.dumps({"providers": {"ibkr": row}}))
    argv = ["place-generations", "--resolved", str(resolved)]
    return source, root, [*argv, "--workspace", str(tmp_path / "real")]


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


def test_placement_is_a_dry_run_then_create_only_and_leaves_the_pointer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, root, argv = _placement(tmp_path)
    before = _tree(root)
    assert tool.main(argv) == 0
    assert '"ibkr": "ABSENT"' in capsys.readouterr().out
    assert _tree(root) == before
    assert tool.main([*argv, "--apply"]) == 0
    assert '"ibkr": "PLACED"' in capsys.readouterr().out
    placed = root / "generations" / source.name
    assert _tree(placed) == _tree(source)
    assert [p.name for p in placed.parent.iterdir()] == [source.name]  # no temp left
    assert (root / "CURRENT.json").read_bytes() == before["CURRENT.json"]
    assert tool.main([*argv, "--apply"]) == 0
    assert '"ibkr": "PRESENT"' in capsys.readouterr().out


@pytest.mark.parametrize("apply", [[], ["--apply"]])
def test_kill_a_different_generation_at_the_destination_is_never_overwritten(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], apply: list[str]
) -> None:
    source, root, argv = _placement(tmp_path)
    other = root / "generations" / source.name
    other.mkdir(parents=True)
    (other / "ibkr-catalog.json").write_text("other")
    before = _tree(root)
    assert tool.main([*argv, *apply]) == 1
    assert "destination generation differs" in capsys.readouterr().err
    assert _tree(root) == before


def test_kill_a_pointer_that_moves_during_placement(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, root, argv = _placement(tmp_path)
    real = tool.place_generation

    def moving(*args: object, **kwargs: object) -> str:
        (root / "CURRENT.json").write_text('{"generation_id": "newer"}')
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(tool, "place_generation", moving)
    assert tool.main([*argv, "--apply"]) == 1
    assert "CURRENT.json changed" in capsys.readouterr().err


def test_a_source_file_its_manifest_does_not_pin_is_not_placed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source, root, argv = _placement(tmp_path)
    (source / "ibkr-catalog.json").write_text("edited")
    assert tool.main([*argv, "--apply"]) == 1
    assert "manifest does not pin" in capsys.readouterr().err
    assert not (root / "generations").exists()
