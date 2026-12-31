"""Hash-bound verification receipts: reuse only while every recorded input is unchanged."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys

import pytest

from quant_engine.core import verification_receipt as vr


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(vr.MODE_ENV, "persist")
    vr.clear_memory_receipts()
    yield
    vr.clear_memory_receipts()


@pytest.fixture
def world(tmp_path: Path) -> dict[str, Path]:
    repo = tmp_path / "repo"
    (repo / "tools").mkdir(parents=True)
    (repo / "tools" / "v.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "uv.lock").write_text("lock\n", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    (data / "a.json").write_text('{"v": 1}', encoding="utf-8")
    (data / "b.json").write_text('{"v": 2}', encoding="utf-8")
    state = tmp_path / "state"
    state.mkdir()
    return {"repo": repo, "data": data, "state": state}


class Verifier:
    """A deterministic function of the files it reads; counts its live runs."""

    def __init__(self, world: dict[str, Path]) -> None:
        self.world = world
        self.live = 0
        self.reused: list[str] = []

    def compute(self) -> dict[str, object]:
        self.live += 1
        total = 0
        for path in sorted(self.world["data"].iterdir()):
            total += json.loads(path.read_text(encoding="utf-8"))["v"]
        probe = (self.world["data"] / "optional.json").exists()
        return {"status": "PASS", "total": total, "optional": probe}

    def run(self, *, identity: str = "spec1") -> dict[str, object]:
        return vr.run_with_receipt(
            "toy",
            {"spec": identity},
            repo_root=self.world["repo"],
            state_root=self.world["state"],
            compute=self.compute,
            on_reuse=self.reused.append,
        )


def test_second_call_reuses_the_receipt_and_returns_an_equal_fresh_object(world):
    v = Verifier(world)
    first = v.run()
    second = v.run()
    assert v.live == 1 and len(v.reused) == 1
    assert first == second == {"status": "PASS", "total": 3, "optional": False}
    second["total"] = 999  # a caller mutating its copy cannot poison the receipt
    assert v.run()["total"] == 3


def test_a_changed_read_file_is_never_served_from_a_stale_receipt(world):
    v = Verifier(world)
    v.run()
    (world["data"] / "a.json").write_text('{"v": 10}', encoding="utf-8")  # tamper
    assert v.run()["total"] == 12
    assert v.live == 2 and v.reused == []


def test_a_new_file_in_a_listed_directory_or_a_newly_present_probe_voids_it(world):
    v = Verifier(world)
    v.run()
    (world["data"] / "optional.json").write_text('{"v": 5}', encoding="utf-8")
    assert v.run() == {"status": "PASS", "total": 8, "optional": True}
    assert v.live == 2


def test_receipt_survives_a_new_process_through_the_state_root(world):
    v = Verifier(world)
    v.run()
    vr.clear_memory_receipts()  # a different process has no memory
    assert v.run()["total"] == 3
    assert v.live == 1 and len(v.reused) == 1
    assert list((vr.receipt_directory(world["state"])).glob("toy-*.json"))


def test_a_tampered_stored_receipt_is_ignored(world):
    v = Verifier(world)
    v.run()
    (path,) = (vr.receipt_directory(world["state"])).glob("toy-*.json")
    document = json.loads(path.read_text(encoding="utf-8"))
    document["body"]["result"] = json.dumps({"status": "PASS", "total": 0})
    path.write_text(json.dumps(document), encoding="utf-8")
    vr.clear_memory_receipts()
    assert v.run()["total"] == 3
    assert v.live == 2


def test_different_spec_identity_or_tool_identity_is_a_different_key(world):
    v = Verifier(world)
    v.run(identity="spec1")
    v.run(identity="spec2")
    assert v.live == 2
    (world["repo"] / "tools" / "v.py").write_text("x = 2\n", encoding="utf-8")
    vr.clear_memory_receipts()  # drops the cached tool identity too
    v.run(identity="spec1")
    assert v.live == 3


def test_a_child_process_makes_the_recording_incomplete_so_nothing_is_stored(world):
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        subprocess.run([sys.executable, "-c", "pass"], check=True)
        return {"status": "PASS"}

    for _ in range(2):
        vr.run_with_receipt(
            "child",
            {},
            repo_root=world["repo"],
            state_root=world["state"],
            compute=compute,
        )
    assert live["n"] == 2


def test_a_non_json_result_is_returned_but_never_stored(world):
    live = {"n": 0}

    def compute() -> object:
        live["n"] += 1
        return {"pair": (1, 2)}  # tuple does not round-trip

    for _ in range(2):
        out = vr.run_with_receipt(
            "tuple",
            {},
            repo_root=world["repo"],
            state_root=world["state"],
            compute=compute,
        )
        assert out == {"pair": (1, 2)}
    assert live["n"] == 2


def test_a_file_that_changes_while_the_verifier_reads_it_voids_the_receipt(world):
    target = world["data"] / "a.json"
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        value = json.loads(target.read_text(encoding="utf-8"))["v"]
        target.write_text('{"v": 77}', encoding="utf-8")  # raced after the read
        return {"seen": value}

    vr.run_with_receipt(
        "race", {}, repo_root=world["repo"], state_root=world["state"], compute=compute
    )
    assert not list((vr.receipt_directory(world["state"])).glob("race-*.json"))


def test_failures_are_never_cached(world):
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        raise ValueError("verifier refused")

    for _ in range(2):
        with pytest.raises(ValueError):
            vr.run_with_receipt(
                "bad",
                {},
                repo_root=world["repo"],
                state_root=world["state"],
                compute=compute,
            )
    assert live["n"] == 2


def test_off_mode_always_runs_live_and_refresh_detects_disagreement(
    world, monkeypatch: pytest.MonkeyPatch
):
    v = Verifier(world)
    v.run()
    monkeypatch.setenv(vr.MODE_ENV, "off")
    v.run()
    assert v.live == 2
    monkeypatch.setenv(vr.MODE_ENV, "refresh")
    v.run()  # runs live, agrees with the stored receipt
    assert v.live == 3
    # a verifier that now answers differently for identical inputs is caught
    (path,) = (vr.receipt_directory(world["state"])).glob("toy-*.json")
    vr.clear_memory_receipts()
    document = json.loads(path.read_text(encoding="utf-8"))
    document["body"]["result"] = json.dumps({"status": "PASS", "total": 0})
    document["receipt_sha256"] = vr._sha(document["body"])  # a self-consistent forgery
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(vr.VerificationReceiptMismatch):
        v.run()


# -- review findings: every one of these must void or refuse the receipt ----------------


def _run(world, name, compute, **extra):
    return vr.run_with_receipt(
        name,
        {},
        repo_root=world["repo"],
        state_root=world["state"],
        compute=compute,
        **extra,
    )


def test_an_optional_file_that_did_not_exist_and_appears_voids_the_receipt(world):
    optional = world["data"] / "override.json"
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        try:
            return {"cfg": json.loads(optional.read_text(encoding="utf-8"))}
        except FileNotFoundError:
            return {"cfg": {}}

    assert _run(world, "opt", compute) == {"cfg": {}}
    assert _run(world, "opt", compute) == {"cfg": {}} and live["n"] == 1
    optional.write_text('{"limit": 0}', encoding="utf-8")
    assert _run(world, "opt", compute) == {"cfg": {"limit": 0}}
    assert live["n"] == 2


def test_path_exists_alone_is_recorded_as_a_probe(world):
    flag = world["data"] / "halt.flag"
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        return {"halted": flag.exists()}  # no listing, no read

    assert _run(world, "flag", compute) == {"halted": False}
    assert _run(world, "flag", compute) == {"halted": False} and live["n"] == 1
    flag.write_text("x", encoding="utf-8")
    assert _run(world, "flag", compute) == {"halted": True}


def test_a_directory_entry_type_swap_changes_the_listing(world):
    entry = world["data"] / "entry"
    entry.write_text("x", encoding="utf-8")
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        return {
            "is_dir": [
                e.is_dir()
                for e in __import__("os").scandir(world["data"])
                if e.name == "entry"
            ]
        }

    _run(world, "types", compute)
    entry.unlink()
    entry.mkdir()
    assert _run(world, "types", compute) == {"is_dir": [True]}
    assert live["n"] == 2


def test_a_written_file_that_is_corrupted_later_voids_the_receipt(world):
    out = world["state"] / "summary.json"
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        out.write_text('{"ok": true}', encoding="utf-8")
        return {"status": "PASS"}

    _run(world, "writer", compute)
    assert _run(world, "writer", compute) == {"status": "PASS"} and live["n"] == 1
    out.write_text("", encoding="utf-8")  # same path, different content
    _run(world, "writer", compute)
    assert live["n"] == 2 and out.read_text(encoding="utf-8") == '{"ok": true}'


def test_a_non_python_file_under_tools_is_part_of_the_read_set(world):
    contract = world["repo"] / "tools" / "contract.json"
    contract.write_text('{"v": 1}', encoding="utf-8")
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        return json.loads(contract.read_text(encoding="utf-8"))

    _run(world, "contract", compute)
    contract.write_text('{"v": 2}', encoding="utf-8")
    assert _run(world, "contract", compute) == {"v": 2} and live["n"] == 2


def test_a_python_source_edit_between_two_calls_in_one_process_changes_the_key(world):
    v = Verifier(world)
    v.run()
    (world["repo"] / "tools" / "v.py").write_text("x = 99\n", encoding="utf-8")
    v.run()  # no clear_memory_receipts(): the identity is recomputed every call
    assert v.live == 2


def test_a_symlink_retarget_with_identical_content_is_detected(world, tmp_path):
    first, second = world["data"] / "one.json", world["data"] / "two.json"
    first.write_text('{"v": 1}', encoding="utf-8")
    second.write_text('{"v": 1}', encoding="utf-8")
    link = tmp_path / "link.json"
    try:
        link.symlink_to(first)
    except OSError:
        pytest.skip("symlinks unavailable")
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        return {
            "link": link.is_symlink(),
            "v": json.loads(link.read_text("utf-8"))["v"],
        }

    _run(world, "link", compute)
    link.unlink()
    link.symlink_to(second)
    _run(world, "link", compute)
    assert live["n"] == 2


def test_a_descriptor_opened_from_a_path_inside_the_run_is_recorded_by_path(world):
    live = {"n": 0}

    def compute() -> dict[str, object]:
        import os

        live["n"] += 1
        fd = os.open(world["data"] / "a.json", os.O_RDONLY)
        with open(fd, "rb") as handle:
            return {"size": len(handle.read())}

    _run(world, "fd", compute)
    _run(world, "fd", compute)
    assert live["n"] == 1
    (world["data"] / "a.json").write_text('{"v": 1000}', encoding="utf-8")
    _run(world, "fd", compute)
    assert live["n"] == 2


def test_refresh_does_not_cry_wolf_when_an_input_legitimately_changed(
    world, monkeypatch: pytest.MonkeyPatch
):
    v = Verifier(world)
    v.run()
    (world["data"] / "a.json").write_text('{"v": 10}', encoding="utf-8")
    monkeypatch.setenv(vr.MODE_ENV, "refresh")
    assert v.run()["total"] == 12  # stale receipt: no comparison, just re-store


def test_a_deleted_receipt_file_is_not_served_from_memory(world):
    v = Verifier(world)
    v.run()
    for path in (vr.receipt_directory(world["state"])).glob("toy-*.json"):
        path.unlink()
    v.run()
    assert v.live == 2


def test_the_source_tree_never_uses_dir_fd_relative_io():
    """The recorder cannot resolve ``dir_fd``-relative paths (documented limit)."""

    root = Path(__file__).resolve().parents[2]
    offenders = [
        str(path.relative_to(root))
        for top in ("tools", "packages")
        for path in (root / top).rglob("*.py")
        if "dir_fd" in path.read_text(encoding="utf-8", errors="ignore")
        and path.name
        not in {
            "verification_receipt.py",
            "publication.py",
        }  # publication.py: commit-time renames, never inside a wrapped verifier
    ]
    assert offenders == []


def test_dir_fd_relative_io_makes_the_recording_incomplete(world):
    import os

    if os.open not in os.supports_dir_fd:
        pytest.skip("dir_fd unsupported on this platform")
    live = {"n": 0}

    def compute() -> dict[str, object]:
        live["n"] += 1
        directory = os.open(world["data"], os.O_RDONLY)
        try:
            return {"size": os.stat("a.json", dir_fd=directory).st_size}
        finally:
            os.close(directory)

    _run(world, "dirfd", compute)
    _run(world, "dirfd", compute)
    assert live["n"] == 2


def test_installing_the_recorder_keeps_os_capability_checks_true(world):
    import os

    before = {
        name: (os.open in getattr(os, name), os.stat in getattr(os, name))
        for name in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks")
    }
    _run(world, "cap", lambda: {"ok": True})  # installs the recorder
    after = {
        name: (os.open in getattr(os, name), os.stat in getattr(os, name))
        for name in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks")
    }
    assert before == after


def test_only_a_pinned_git_show_child_is_allowed():
    sha = "a" * 40
    assert vr.allowed_child_command(["git", "show", f"{sha}:contracts/x.json"])
    assert vr.allowed_child_command(f"git show {sha}:contracts/x.json")
    assert not vr.allowed_child_command(["git", "show", "HEAD:contracts/x.json"])
    assert not vr.allowed_child_command(["git", "status"])
    assert not vr.allowed_child_command(["gh", "api", "x"])
    assert not vr.allowed_child_command(["git", "show", f"{sha}:a", "--textconv"])


def test_default_mode_keeps_receipts_in_this_process_only(
    world, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv(vr.MODE_ENV, raising=False)
    v = Verifier(world)
    v.run()
    v.run()
    assert v.live == 1 and len(v.reused) == 1  # in-process verify-once
    assert not vr.receipt_directory(world["state"]).exists()  # nothing persisted
    vr.clear_memory_receipts()  # a new process has nothing
    v.run()
    assert v.live == 2


def test_a_declared_tree_is_part_of_the_read_set(world):
    tree = world["data"] / "generation"
    (tree / "sub").mkdir(parents=True)
    (tree / "a.bin").write_bytes(b"1")
    (tree / "sub" / "b.bin").write_bytes(b"2")
    live = {"n": 0}

    def compute() -> dict[str, object]:
        import sys

        live["n"] += 1
        sys.audit("quant_engine.read_tree", str(tree))  # handle-based capture
        return {"status": "PASS"}

    _run(world, "tree", compute)
    _run(world, "tree", compute)
    assert live["n"] == 1
    (tree / "sub" / "b.bin").write_bytes(
        b"3"
    )  # a file only the tree declaration covers
    _run(world, "tree", compute)
    assert live["n"] == 2
    (tree / "c.bin").write_bytes(b"x")  # a new file in the declared tree
    _run(world, "tree", compute)
    assert live["n"] == 3


def test_a_pinned_git_child_does_not_void_the_recording_but_another_one_does(world):
    recorder = vr._Recorder()
    sha = "b" * 40
    recorder.on_event("subprocess.Popen", (None, f"git show {sha}:x.json", ".", None))
    recorder.on_event("_winapi.CreateProcess", (None, "\x02", "."))
    assert recorder.incomplete == []
    recorder.on_event("_winapi.CreateProcess", (None, "\x02", "."))
    assert recorder.incomplete == ["_winapi.CreateProcess"]


def test_allowed_read_only_children_are_exactly_these():
    sha = "c" * 40
    assert vr.allowed_child_command(f"git -C C:/repo show {sha}:docs/x.json")
    assert vr.allowed_child_command(
        "git -C C:/repo rev-parse --show-toplevel HEAD^{commit}"
    )
    assert vr.allowed_child_command("git -C C:/repo rev-parse HEAD^{tree}")
    assert not vr.allowed_child_command("git -C C:/repo rev-parse main^{tree}")
    assert vr.allowed_child_command('C:/Windows/system32/cmd.exe /c "ver"')
    assert not vr.allowed_child_command("git -C C:/repo checkout main")
    assert not vr.allowed_child_command("git -C C:/repo show HEAD:docs/x.json")
    assert not vr.allowed_child_command("cmd.exe /c del x")


_STAGE = """
import json, sys
from pathlib import Path
from quant_engine.core import verification_receipt as vr

repo, data, state = (Path(a) for a in sys.argv[1:4])
events = []

def compute():
    events.append("LIVE")
    total = 0
    for path in sorted(data.iterdir()):
        value = json.loads(path.read_text(encoding="utf-8"))["v"]
        if value >= 5:
            raise SystemExit("verifier refuses: value out of range")
        total += value
    return {"status": "PASS", "total": total}

result = vr.run_with_receipt(
    "toy", {"spec": "s"}, repo_root=repo, state_root=state, compute=compute,
    on_reuse=lambda _sha: events.append("REUSED"),
)
print(events[0] if events else "?", result["total"])
"""


def _stage(world, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    script = tmp_path / "stage.py"
    script.write_text(_STAGE, encoding="utf-8")
    return subprocess.run(
        [
            sys.executable,
            str(script),
            str(world["repo"]),
            str(world["data"]),
            str(world["state"]),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**__import__("os").environ, vr.MODE_ENV: "persist"},
    )


def test_cross_stage_a_one_byte_tamper_after_a_pass_forces_a_rerun_that_refuses(
    world, tmp_path
):
    first = _stage(world, tmp_path)  # stage N: passes, stores a receipt
    assert first.returncode == 0 and first.stdout.split() == ["LIVE", "3"], first
    second = _stage(world, tmp_path)  # stage N+1, new process, same bytes: reuse
    assert second.returncode == 0 and second.stdout.split() == ["REUSED", "3"], second
    # one byte of an input the verifier read changes between the stages
    (world["data"] / "a.json").write_text('{"v": 9}', encoding="utf-8")
    third = _stage(world, tmp_path)
    assert third.returncode != 0 and "verifier refuses" in third.stderr, third
    assert "REUSED" not in third.stdout


class BlobVerifier(Verifier):
    """Returns a non-JSON result (bytes and tuples), as a rendered bundle does."""

    def compute(self) -> dict[str, object]:  # type: ignore[override]
        base = super().compute()
        return {"files": {"a": b"\x00\xff" * 4}, "pair": (Path("x"), "s"), **base}

    def run(self, *, identity: str = "spec1") -> dict[str, object]:
        import pickle

        return vr.run_with_receipt(
            "blob",
            {"spec": identity},
            repo_root=self.world["repo"],
            state_root=self.world["state"],
            compute=self.compute,
            on_reuse=self.reused.append,
            blob_codec=(
                lambda value: pickle.dumps(value, protocol=4),
                vr._restricted_loads,
            ),
        )


def test_blob_result_is_reused_with_its_exact_types_after_digest_check(world):
    v = BlobVerifier(world)
    first = v.run()
    vr.clear_memory_receipts()  # a new process
    second = v.run()
    assert v.live == 1 and len(v.reused) == 1
    assert second == first and isinstance(second["pair"], tuple)
    assert list(vr.receipt_directory(world["state"]).glob("blob-*.blob"))


def test_a_tampered_or_missing_blob_is_never_loaded(world):
    v = BlobVerifier(world)
    v.run()
    (blob,) = vr.receipt_directory(world["state"]).glob("blob-*.blob")
    blob.write_bytes(blob.read_bytes() + b"x")  # one appended byte
    vr.clear_memory_receipts()
    assert v.run()["total"] == 3
    assert v.live == 2 and v.reused == []
    blob.unlink()
    vr.clear_memory_receipts()
    v.run()
    assert v.live == 3


def test_a_changed_input_voids_a_blob_receipt_and_default_mode_writes_no_blob(
    world, monkeypatch
):
    v = BlobVerifier(world)
    v.run()
    (world["data"] / "a.json").write_text('{"v": 10}', encoding="utf-8")
    assert v.run()["total"] == 12 and v.live == 2
    monkeypatch.delenv(vr.MODE_ENV)
    for stale in vr.receipt_directory(world["state"]).glob("*"):
        stale.unlink()
    vr.clear_memory_receipts()
    BlobVerifier(world).run()
    assert not list(vr.receipt_directory(world["state"]).glob("*.blob"))


_FORGED_MARKER = {"ran": False}


def _forged_call() -> str:
    _FORGED_MARKER["ran"] = True
    return "pwned"


class _Forged:
    def __reduce__(self):
        return (_forged_call, ())


def test_a_forged_sidecar_with_a_matching_receipt_digest_never_executes(world):
    """The digest sits beside the blob, so a writer of the state root can forge both;
    the loader must still refuse any callable and fall back to a live run."""
    import pickle

    v = BlobVerifier(world)
    v.run()
    directory = vr.receipt_directory(world["state"])
    (blob,) = directory.glob("blob-*.blob")
    (receipt_path,) = directory.glob("blob-*.json")
    forged = pickle.dumps(_Forged(), protocol=4)
    blob.write_bytes(forged)
    document = json.loads(receipt_path.read_bytes())
    body = document["body"]
    body["result"] = json.dumps(
        {"blob_sha256": __import__("hashlib").sha256(forged).hexdigest()},
        sort_keys=True,
        separators=(",", ":"),
    )
    document["receipt_sha256"] = vr._sha(body)
    receipt_path.write_bytes(json.dumps(document).encode())
    vr.clear_memory_receipts()
    _FORGED_MARKER["ran"] = False
    result = v.run()
    assert _FORGED_MARKER["ran"] is False
    assert result["total"] == 3 and v.live == 2 and v.reused == []


def test_restricted_loader_refuses_builtin_callables_and_off_mode_computes_live(
    world, monkeypatch
):
    import pickle

    class _Bytes:
        def __reduce__(self):
            return (bytes, (10,))

    with pytest.raises(pickle.UnpicklingError):
        vr._restricted_loads(pickle.dumps(_Bytes(), protocol=4))
    assert vr._restricted_loads(pickle.dumps({"a": (b"x", [1, 2.5, None])})) == {
        "a": (b"x", [1, 2.5, None])
    }
    monkeypatch.setenv(vr.RENDER_REUSE_ENV, "provisional")
    monkeypatch.setenv(vr.RENDER_STATE_ENV, str(world["state"]))
    monkeypatch.setenv(vr.RENDER_TOKEN_ENV, _provisional_stamp(world["state"].parent))
    monkeypatch.setenv(vr.MODE_ENV, "off")
    calls = []
    for _ in range(2):
        vr.reuse_render(
            "x", [], {}, repo_root=world["repo"], compute=lambda: calls.append(1)
        )
    assert len(calls) == 2 and not list(world["state"].rglob("*"))


def test_an_unpicklable_result_is_served_live_and_stores_nothing(world):
    import types

    v = BlobVerifier(world)
    base = v.compute

    def compute() -> dict[str, object]:
        out = base()
        out["view"] = types.MappingProxyType({"k": 1})  # not picklable
        return out

    result = vr.run_with_receipt(
        "blob",
        {"spec": "unpicklable"},
        repo_root=world["repo"],
        state_root=world["state"],
        compute=compute,
        blob_codec=(
            lambda value: __import__("pickle").dumps(value),
            vr._restricted_loads,
        ),
    )
    assert result["view"]["k"] == 1
    assert not list(vr.receipt_directory(world["state"]).glob("blob-*"))


def _provisional_stamp(cycle):
    """Write the stamp and the cycle's own resolved manifest the way a refresh cycle has them;
    return the token the driver would hand to its stages."""
    import hashlib
    import json as _json

    cycle.mkdir(parents=True, exist_ok=True)
    (cycle / "resolved-cycle.json").write_bytes(b'{"cycle_manifest_sha256": "m1"}')
    raw = _json.dumps(
        {
            "tier": "PROVISIONAL",
            "not_a_release": True,
            "schema_version": "qe-provisional-refresh/1",
            "cycle_manifest_sha256": "m1",
        }
    ).encode("utf-8")
    (cycle / "PROVISIONAL.json").write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def test_inherited_render_vars_without_the_token_render_live_and_store_nothing(
    world, monkeypatch
):
    monkeypatch.setenv(vr.RENDER_REUSE_ENV, "provisional")
    monkeypatch.setenv(vr.RENDER_STATE_ENV, str(world["state"]))
    calls = []
    for _ in range(2):  # no run id, then a foreign one: both render live
        vr.reuse_render(
            "x", [], {}, repo_root=world["repo"], compute=lambda: calls.append(1)
        )
        monkeypatch.setenv(vr.RENDER_TOKEN_ENV, "0" * 64)
    assert len(calls) == 2 and not list(world["state"].rglob("*"))
    assert not vr.render_reuse_enabled()
    monkeypatch.setenv(vr.RENDER_TOKEN_ENV, _provisional_stamp(world["state"].parent))
    assert vr.render_reuse_enabled()


def test_a_stamp_for_another_manifest_or_schema_yields_no_token(tmp_path):
    _provisional_stamp(tmp_path)
    assert vr.provisional_token(tmp_path)
    (tmp_path / "resolved-cycle.json").write_bytes(
        b'{"cycle_manifest_sha256": "other"}'
    )
    assert vr.provisional_token(tmp_path) is None  # stamp belongs to another manifest
    (tmp_path / "resolved-cycle.json").unlink()
    assert vr.provisional_token(tmp_path) is None  # no manifest of its own
    _provisional_stamp(tmp_path)
    stamp = (
        (tmp_path / "PROVISIONAL.json").read_bytes().replace(b"refresh/1", b"refresh/2")
    )
    (tmp_path / "PROVISIONAL.json").write_bytes(stamp)
    assert vr.provisional_token(tmp_path) is None  # wrong schema


def test_render_reuse_covers_only_its_own_cycle(tmp_path):
    env = {vr.RENDER_STATE_ENV: str(tmp_path / "c1" / "render-cache")}
    assert vr.render_reuse_covers(tmp_path / "c1" / "out", env)
    assert not vr.render_reuse_covers(tmp_path / "c2" / "out", env)
    assert not vr.render_reuse_covers(tmp_path / "c1" / ".." / "c2", env)
    assert not vr.render_reuse_covers(tmp_path, {})


def _worker_total(folder: Path) -> int:
    total = sum(json.loads(p.read_bytes())["v"] for p in sorted(folder.iterdir()))
    return total + (100 if (folder.parent / "optional.json").exists() else 0)


def _pooled(world, live: list[int], extra=lambda: None):
    def compute() -> dict[str, object]:
        live.append(1)
        with ProcessPoolExecutor(1, multiprocessing.get_context("spawn")) as pool:
            _future, finish = vr.submit_recorded(pool, _worker_total, world["data"])
            total = finish()
        extra()
        return {"total": total}

    return lambda: _run(world, "pooled", compute)


def test_a_file_only_a_worker_read_is_part_of_the_read_set(world):
    live: list[int] = []
    run = _pooled(world, live)
    assert run() == run() == {"total": 3}
    assert len(live) == 1
    (world["data"] / "b.json").write_text('{"v": 5}', encoding="utf-8")
    assert run() == {"total": 6}
    (world["data"] / "c.json").write_text('{"v": 1}', encoding="utf-8")
    assert run() == {"total": 7}
    (world["data"].parent / "optional.json").write_text("{}", encoding="utf-8")
    assert run() == {"total": 107}
    assert len(live) == 4


def test_any_other_child_beside_the_workers_still_stores_nothing(world):
    live: list[int] = []
    run = _pooled(
        world,
        live,
        lambda: subprocess.run([sys.executable, "-c", "pass"], check=True) and None,
    )
    assert run() == run()
    assert len(live) == 2


def test_a_plain_pool_whose_reads_are_unknown_stores_nothing(world):
    live: list[int] = []

    def compute() -> dict[str, object]:
        live.append(1)
        with ProcessPoolExecutor(1, multiprocessing.get_context("spawn")) as pool:
            return {"total": pool.submit(_worker_total, world["data"]).result()}

    assert _run(world, "plain", compute) == _run(world, "plain", compute)
    assert len(live) == 2


def test_processes_that_saw_one_file_in_two_states_store_nothing():
    recorder = vr._Recorder()
    seen = {k: {} for k in ("reads", "listings", "probes", "trees", "matches")}
    seen |= {"writes": set(), "incomplete": []}
    recorder.absorb({**seen, "reads": {"x": (1, 1)}})
    assert not recorder.incomplete
    recorder.absorb({**seen, "reads": {"x": (1, 2)}})
    assert recorder.incomplete == ["processes disagree on x"]


def test_a_step_that_cannot_be_pickled_is_refused_before_the_pool_sees_it():
    with ProcessPoolExecutor(1, multiprocessing.get_context("spawn")) as pool:
        with pytest.raises((AttributeError, TypeError, vr.pickle.PicklingError)):
            vr.submit_recorded(pool, lambda: None)


def test_checks_share_one_full_render_until_an_input_changes(
    world, tmp_path, monkeypatch
):
    monkeypatch.setenv(vr.CHECK_RECEIPT_ENV, str(tmp_path / "checked"))
    live: list[int] = []

    def render() -> tuple[dict[str, bytes], dict[str, object]]:
        live.append(1)
        raw = (world["data"] / "a.json").read_bytes()
        return {"index.html": raw}, {"v": json.loads(raw)["v"]}

    def check(mode: str = "persist"):
        vr.clear_memory_receipts()  # every check is its own process
        monkeypatch.setenv(vr.MODE_ENV, mode)
        return vr.reuse_verified_render(
            "render", [world["data"]], {}, repo_root=world["repo"], compute=render
        )

    assert check() == check() == ({"index.html": b'{"v": 1}'}, {"v": 1})
    assert len(live) == 1
    (world["data"] / "a.json").write_text('{"v": 9}', encoding="utf-8")
    assert check()[1] == {"v": 9}
    assert len(live) == 2
    check("off")
    check("refresh")
    assert len(live) == 4
    monkeypatch.delenv(vr.CHECK_RECEIPT_ENV)
    check()
    assert len(live) == 5


def test_a_repeated_check_runs_once_per_cycle_and_only_where_the_driver_says(
    world, tmp_path, monkeypatch
):
    live: list[int] = []

    def check() -> dict[str, object]:
        def compute() -> dict[str, object]:
            live.append(1)
            value = json.loads((world["data"] / "a.json").read_bytes())["v"]
            if value < 0:
                raise ValueError("refused")
            return {"v": value}

        vr.clear_memory_receipts()  # another process
        return vr.reuse_check(
            "admission", [world["data"]], {}, repo_root=world["repo"], compute=compute
        )

    assert check() == check() and len(live) == 2  # no cycle directory: always live
    monkeypatch.setenv(vr.CHECK_RECEIPT_ENV, str(tmp_path / "cycle"))
    assert check() == check() == {"v": 1} and len(live) == 3
    (world["data"] / "a.json").write_text('{"v": -1}', encoding="utf-8")
    for _attempt in range(2):  # a refusal is never remembered
        with pytest.raises(ValueError, match="refused"):
            check()
    assert len(live) == 5


def test_a_reused_inner_check_still_counts_as_an_input_of_the_outer_one(
    world, tmp_path, monkeypatch
):
    monkeypatch.setenv(vr.CHECK_RECEIPT_ENV, str(tmp_path / "cycle"))
    monkeypatch.setenv(vr.MODE_ENV, "persist")
    inner_file, absent = world["data"] / "a.json", world["data"] / "absent.json"
    live: list[str] = []

    def inner() -> int:
        def compute() -> int:
            live.append("inner")
            value = int(json.loads(inner_file.read_bytes())["v"])
            return value + (1000 if absent.exists() else 0)

        return vr.reuse_check("inner", [], {}, repo_root=world["repo"], compute=compute)

    def outer() -> int:
        def compute() -> int:
            live.append("outer")
            return inner() * 2

        vr.clear_memory_receipts()  # another process
        return vr.reuse_check("outer", [], {}, repo_root=world["repo"], compute=compute)

    vr.clear_memory_receipts()
    assert inner() == 1
    assert outer() == 2 and live == ["inner", "outer"]  # the inner result was reused
    assert outer() == 2 and live == ["inner", "outer"]  # and so is the outer one now
    inner_file.write_text('{"v": 5}', encoding="utf-8")
    assert outer() == 10  # a file only the reused inner check read
    absent.write_text("{}", encoding="utf-8")
    assert outer() == 2010  # a file only the reused inner check looked for
    monkeypatch.setenv(vr.MODE_ENV, "refresh")
    assert outer() == 2010  # a full live run agrees with the nested receipt


def test_child_matches_ignores_unrelated_files_and_sees_a_second_match(
    world, tmp_path, monkeypatch
):
    monkeypatch.setenv(vr.CHECK_RECEIPT_ENV, str(tmp_path / "cycle"))
    monkeypatch.setenv(vr.MODE_ENV, "persist")
    parent = tmp_path / "run"
    (parent / "a").mkdir(parents=True)
    (parent / "a" / "note.json").write_text("{}", encoding="utf-8")
    live: list[int] = []

    def check() -> int:
        def compute() -> int:
            live.append(1)
            return len(vr.child_matches(parent, "note.json"))

        vr.clear_memory_receipts()  # another process
        return vr.reuse_check("where", [], {}, repo_root=world["repo"], compute=compute)

    assert check() == 1
    (parent / "unrelated.log").write_text("x", encoding="utf-8")
    (parent / "b").mkdir()
    assert check() == 1 and len(live) == 1
    (parent / "b" / "note.json").write_text("{}", encoding="utf-8")
    assert check() == 2 and len(live) == 2
    (parent / "a" / "note.json").unlink()
    assert check() == 1 and len(live) == 3
    for name in ("*.json", "a/b", "..", ""):
        with pytest.raises(ValueError):
            vr.child_matches(parent, name)


def test_a_pdf_text_child_is_covered_by_the_hash_of_the_pdf_and_of_the_program(
    world, tmp_path, monkeypatch
):
    monkeypatch.setenv(vr.CHECK_RECEIPT_ENV, str(tmp_path / "cycle"))
    monkeypatch.setenv(vr.MODE_ENV, "persist")
    pdf, program = tmp_path / "a b.pdf", tmp_path / "pdftotext.exe"
    pdf.write_bytes(b"one")
    program.write_bytes(b"v1")
    monkeypatch.setattr(vr.shutil, "which", lambda _name: str(program))
    live: list[int] = []

    def check() -> int:
        def compute() -> int:
            live.append(1)
            line = subprocess.list2cmdline(["pdftotext", "-layout", str(pdf), "-"])
            for command in (line, "pdftotext -v"):
                sys.audit("subprocess.Popen", None, command, None, None)
                sys.audit("_winapi.CreateProcess", None, "x", None)
            return len(live)

        vr.clear_memory_receipts()  # another process
        return vr.reuse_check("pdf", [], {}, repo_root=world["repo"], compute=compute)

    assert check() == check() == 1
    pdf.write_bytes(b"two")
    assert check() == check() == 2
    program.write_bytes(b"v2")
    assert check() == check() == 3
    for refused in (
        ["pdftotext", "-layout", "x.pdf", "out.txt"],
        ["pdftotext", "-layout", "-opw", "-"],
        ["other", "-layout", "x.pdf", "-"],
    ):
        assert vr.file_reader_child(refused) is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows device namespace")
def test_device_namespace_paths_are_not_recorded_as_inputs(
    world, monkeypatch: pytest.MonkeyPatch
):
    """A child's pipe name is new on every run: recorded, refresh mode can never match."""

    runs: list[int] = []

    def compute() -> dict[str, object]:
        runs.append(1)
        os.path.exists(rf"\\.\pipe\qe-test-{os.getpid()}-{len(runs)}")
        with open(os.devnull, "rb"):
            pass
        return {"status": "PASS"}

    _run(world, "device", compute)
    monkeypatch.setenv(vr.MODE_ENV, "refresh")
    _run(world, "device", compute)
    (receipt,) = vr.receipt_directory(world["state"]).glob("device-*.json")
    assert r"\\\\.\\" not in receipt.read_text(encoding="utf-8")
