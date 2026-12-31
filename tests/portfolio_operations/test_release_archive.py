"""A committed release is archived completely, provably, and before its scratch folder is deleted."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import sys
from typing import Any
import zipfile

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools"))

import release_archive as tool  # noqa: E402
import release_cache_base  # noqa: E402


def _text(value: Any) -> str:
    return json.dumps(value)


# made up at run time: the repository's own privacy check refuses such literals, and rightly
VALUE = "not-real-" + "v" * 12
LOGIN_HEADER = _text({"name": "Cookie", "value": VALUE})


def _put(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    return path


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setattr(tool, "SHARDS", 2)
    return _world(tmp_path, "a" * 64, "2026-12-18")


def _world(tmp: Path, release: str, cutoff: str) -> dict[str, Any]:
    scratch = tmp / f"scratch-{cutoff}"
    cycle, workspace = scratch / "world" / "c", tmp / "workspace"
    overlay, run = cycle / "cache", cycle / "out"
    _put(scratch / "captures" / "prices.csv", "day,close\n" + cutoff)
    _put(scratch / "world" / "in" / "same-prices.csv", "day,close\n" + cutoff)
    _put(cycle / "ledger-spec.json", "{}")
    _put(cycle / "in" / "spec.json", '{"prep": 1}')
    _put(cycle / "logs" / "attended.log", "left out: the run wrote it")
    _put(cycle / "out" / "report.json", "{}")
    _put(cycle / tool.DRIVER_STATE, '{"stages": {}}')
    _put(overlay / ".decomposition-index" / "k.json", '{"fit": 1}')
    _put(overlay / release_cache_base.OVERLAY_MARKER, _text({"run_root": str(run)}))
    _put(run / release_cache_base.RUN_STATE, _text({"state": "PASSED"}))
    _put(run / release_cache_base.RECIPE, _text({"release_commit": "c" * 40}))
    outside = _put(tmp / "elsewhere" / f"returns-{cutoff}.csv", "r")
    _put(scratch / "world" / "in" / "sources.json", _text({"file": str(outside)}))
    manifest = _put(tmp / "elsewhere" / f"cm-{cutoff}.json", "{}")
    coordination = workspace / "dataPortfolio" / "releases"
    _put(
        coordination / "CURRENT_RELEASE.json",
        _text({"release_id": release, "state": "COMMITTED"}),
    )
    config = {
        "scratch_roots": [str(scratch)],
        "cycle": str(cycle),
        "run": str(run),
        "retained_cache_root": str(overlay),
        "coordination_root": str(coordination),
        "source_workspace": str(workspace),
        "requested_as_of": cutoff,
        "cycle_manifest": str(manifest),
        "code_commit": "c" * 40,
    }
    return {
        "tmp": tmp,
        "scratch": scratch,
        "cycle": cycle,
        "workspace": workspace,
        "outside": outside,
        "config": _put(scratch / "run.json", _text(config)),
        "result": _put(
            cycle / "production" / "execute-commit.json",
            _text({"release_id": release, "release_state": "COMMITTED"}),
        ),
        "root": tmp / "archives",
    }


def _create(world: dict[str, Any]) -> dict[str, Any]:
    return tool.create(world["config"], world["result"], world["root"])


def _shown(archive: Path) -> dict[str, dict[str, Any]]:
    manifest = json.loads((archive / tool.MANIFEST).read_bytes())
    return {Path(e["path"]).as_posix(): e for e in manifest["inputs"]}


def test_the_archive_holds_the_inputs_and_not_what_the_run_wrote(
    world: dict[str, Any],
) -> None:
    receipt = _create(world)
    archive = tool.latest(world["root"].resolve())
    assert archive.name == receipt["archive"] and receipt["status"] == "VERIFIED"
    names = {name.split("/", 1)[-1] for name in _shown(archive)}
    assert {
        "captures/prices.csv",
        "world/in/same-prices.csv",
        "world/c/ledger-spec.json",
        "world/c/in/spec.json",
        "run.json",
    } <= names
    assert not any("logs" in n or "/out/" in n or "/cache/" in n for n in names)
    # the config names one file outside the run folder, an archived JSON file names the other
    assert any(n.startswith("cm-") for n in names)
    assert any(world["outside"].name in n for n in names)
    prices = hashlib.sha256((world["scratch"] / "captures/prices.csv").read_bytes())
    stored = [
        name
        for shard in archive.glob("inputs-*.zip")
        for name in zipfile.ZipFile(shard).namelist()
    ]
    assert stored.count(prices.hexdigest()) == 1  # equal files are stored once


def test_restore_gives_back_every_file_and_a_base_the_next_run_accepts(
    world: dict[str, Any],
) -> None:
    _create(world)
    root, dest, base = world["root"], world["tmp"] / "back", world["tmp"] / "n" / "base"
    args = ["restore", "--archive-root", str(root), "--dest", str(dest)]
    assert tool.main([*args, "--cache-base", str(base)]) == 0
    assert (base / ".decomposition-index" / "k.json").read_text() == '{"fit": 1}'
    assert release_cache_base.main(["verify", "--base", str(base)]) == 0
    for shown, entry in _shown(tool.latest(root.resolve())).items():
        content = (dest / shown).read_bytes()
        assert hashlib.sha256(content).hexdigest() == entry["sha256"]
    # a second restore over it is refused, not merged
    assert tool.main(args) == 1


def test_a_file_with_login_data_is_withheld_and_restored_from_the_governed_copy(
    world: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    har = _put(world["scratch"] / "captures" / "session.har", LOGIN_HEADER).read_bytes()
    packed = gzip.compress(har + b" ")
    _put(world["scratch"] / "captures" / "session.gz", packed)
    sha = hashlib.sha256(har).hexdigest()
    _put(
        world["workspace"] / f"dataX/source-runs/r1/artifacts/objects/{sha[:2]}/{sha}",
        har,
    )
    receipt = _create(world)
    assert receipt["withheld"] == 2
    assert [Path(p).name for p in receipt["withheld_without_governed_copy"]] == [
        "session.gz"
    ]
    archive = tool.latest(world["root"].resolve())
    for shard in archive.glob("*.zip"):
        with zipfile.ZipFile(shard) as zipped:
            assert all(VALUE.encode() not in zipped.read(n) for n in zipped.namelist())
    dest = world["tmp"] / "back"
    code = tool.main(
        ["restore", "--archive-root", str(world["root"]), "--dest", str(dest)]
        + ["--workspace", str(world["workspace"])]
    )
    assert code == 1 and "not restored: 1 file" in capsys.readouterr().err
    assert (dest / world["scratch"].name / "captures/session.har").read_bytes() == har


@pytest.mark.parametrize(
    "content",
    [
        LOGIN_HEADER,
        LOGIN_HEADER.replace('"', '\\"'),
        _text({"authorization": "Bearer " + VALUE}),
        ": ".join(["Set-" + "Cookie", "id=" + VALUE]),
        _text({"_".join(["access", "token"]): VALUE}),
        "eyJ" + "h" * 12 + ".eyJ" + "z" * 12 + ".",
        "token" + " = " + _text(VALUE),
    ],
)
def test_login_data_is_recognised(content: str) -> None:
    assert tool.holds_login(content.encode())


@pytest.mark.parametrize(
    "content",
    [
        '{"name": "Cookie", "value": "[REDACTED]"}',
        _text({"_".join(["access", "token"]): "<redacted>"}),
        "date,token\n2026-12-18,4",
        '{"name": "Cookies and cream", "value": "12.50"}',
    ],
)
def test_ordinary_data_is_not_mistaken_for_login_data(content: str) -> None:
    assert not tool.holds_login(content.encode())


def test_only_the_newest_archive_keeps_saved_calculations(
    world: dict[str, Any],
) -> None:
    first = _create(world)["archive"]
    newer = _world(world["tmp"], "b" * 64, "2026-12-25")
    receipt = _create(newer)
    assert receipt["older_caches_removed"] == [first]
    root = world["root"].resolve()
    old = root / first
    assert not list(old.glob("cache-*.zip")) and list(old.glob("inputs-*.zip"))
    assert tool.latest(root).name == receipt["archive"]
    assert list(tool.latest(root).glob("cache-*.zip"))
    args = ["--archive-root", str(root), "--archive", first]
    assert tool.main(["verify", *args]) == 0  # its inputs are still proved
    base = str(world["tmp"] / "base")
    assert tool.main(["restore", *args, "--cache-base", base]) == 1


def test_an_unproved_new_archive_moves_nothing_and_a_retry_finishes_it(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _create(world)["archive"]
    root = world["root"].resolve()
    pointer = (root / tool.LATEST).read_bytes()
    newer = _world(world["tmp"], "b" * 64, "2026-12-25")
    real = tool.shutil.copyfile

    def damage(source: str, target: str) -> None:
        real(source, target)
        with open(target, "r+b") as handle:
            handle.write(b"XXXX")

    with monkeypatch.context() as broken:
        broken.setattr(tool.shutil, "copyfile", damage)
        with pytest.raises(tool.ArchiveError, match="differs from what was built"):
            _create(newer)
    assert (root / tool.LATEST).read_bytes() == pointer
    assert list((root / first).glob("cache-*.zip"))
    assert _create(newer)["older_caches_removed"] == [first]
    again = _create(newer)  # a rerun of the finished stage changes nothing
    assert again["older_caches_removed"] == [] and again["status"] == "VERIFIED"


@pytest.mark.parametrize("group", ["inputs", "cache"])
def test_a_damaged_archive_is_refused(world: dict[str, Any], group: str) -> None:
    _create(world)
    shard = next(tool.latest(world["root"].resolve()).glob(f"{group}-*.zip"))
    names = zipfile.ZipFile(shard).namelist()
    with zipfile.ZipFile(shard, "w") as zipped:
        for name in names:
            zipped.writestr(name, b"other bytes")
    args = ["--archive-root", str(world["root"])]
    assert tool.main(["verify", *args]) == 1
    where = world["tmp"] / "back"
    flag = "--dest" if group == "inputs" else "--cache-base"
    assert tool.main(["restore", *args, flag, str(where)]) == 1


def test_a_changed_manifest_is_not_the_one_the_pointer_names(
    world: dict[str, Any],
) -> None:
    _create(world)
    manifest = tool.latest(world["root"].resolve()) / tool.MANIFEST
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    assert tool.main(["verify", "--archive-root", str(world["root"])]) == 1


def test_only_the_live_committed_release_is_archived(world: dict[str, Any]) -> None:
    _put(world["result"], _text({"release_id": "d" * 64, "release_state": "COMMITTED"}))
    with pytest.raises(tool.ArchiveError, match="not the live release"):
        _create(world)
    _put(world["result"], _text({"release_id": "a" * 64, "release_state": "DRY"}))
    with pytest.raises(tool.ArchiveError, match="no committed release"):
        _create(world)
    assert not world["root"].exists()


def test_a_lost_file_the_config_names_is_refused_unless_it_is_accepted_by_name(
    world: dict[str, Any],
) -> None:
    config = json.loads(world["config"].read_bytes())
    Path(config["cycle_manifest"]).unlink()
    with pytest.raises(tool.ArchiveError, match="cycle_manifest is unreadable"):
        _create(world)
    accepted = tool.create(
        world["config"],
        world["result"],
        world["root"],
        allow_missing=["cycle_manifest"],
    )
    assert accepted["missing"] == ["cycle_manifest"]


def test_a_release_cannot_finish_without_its_archive() -> None:
    graph = json.loads(
        (REPO_ROOT / "ops" / "mvp2-release" / "release-stages.json").read_bytes()
    )
    stages = {stage["id"]: stage for stage in graph["stages"]}
    assert "archive" in stages["pack-evidence"]["requires"]
    assert stages["archive"]["only_ceremony"] == "full"
    assert stages["archive"]["checks"][0]["equals"] == "VERIFIED"
    assert "release-archive.json" in stages["pack-evidence"]["argv"]


def test_a_swept_predecessor_is_written_back_from_its_archive(
    world: dict[str, Any],
) -> None:
    _create(world)
    root, run_config = world["root"].resolve(), world["config"]
    lost = world["scratch"] / "captures" / "prices.csv"
    before = lost.read_bytes()
    lost.unlink()
    run_config.unlink()
    found = tool.predecessor_run(root, None, restore_into=world["workspace"])
    assert Path(found) == run_config.resolve()
    assert lost.read_bytes() == before
    run_config.unlink()
    with pytest.raises(tool.ArchiveError, match="missing"):
        tool.predecessor_run(root, None, restore_into=None)
