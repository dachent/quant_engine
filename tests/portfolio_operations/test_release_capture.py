"""The capture gate: a login is released only when every file is whole and its build passes."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import capture_refresh  # noqa: E402
import release_capture  # noqa: E402


@pytest.fixture
def world(tmp_path, monkeypatch):
    inventory = tmp_path / "inventory.json"
    inventory.write_text(json.dumps({"john_hancock_nav": {"a.json": 0, "b.json": 0}}))
    monkeypatch.setattr(
        release_capture.capture_required_list, "check", lambda _root: inventory
    )
    sources = release_capture.load_sources(
        release_capture.CONTRACT, repo_root=release_capture.REPO
    )
    one = sources["john_hancock_nav"]
    one = one.__class__(**{**one.__dict__, "items": ()})
    monkeypatch.setattr(
        release_capture, "load_sources", lambda *_a, **_k: {one.source_id: one}
    )
    run = tmp_path / "ev" / one.source_id / "r1"
    run.mkdir(parents=True)
    (run / "a.json").write_text('{"v": 1}')
    (run / "b.json").write_text('{"v": 2}')
    capture_refresh.record(run, one)
    config = {"world": str(tmp_path / "world"), "evidence_root": str(tmp_path / "ev")}

    def go(window="OK"):
        return release_capture.session(
            config,
            "2026-12-24",
            data_root=tmp_path,
            window_state=lambda _s: window,
        )

    return run, go


@pytest.mark.parametrize("harm", ["remove", "truncate"])
def test_harmed_file_keeps_the_login_open(world, harm, capsys):
    run, go = world
    if harm == "remove":
        os.remove(run / "a.json")
    else:
        (run / "a.json").write_text('{"v"')
    assert go() == 1
    assert "KEEP JOHN_HANCOCK OPEN" in capsys.readouterr().out


def test_release_then_resume_fetches_nothing_and_notices_damage(world, capsys):
    run, go = world
    assert go() == 0
    assert "RELEASE JOHN_HANCOCK" in capsys.readouterr().out
    assert go(window="ABSENT") == 0  # no sign-in asked for a released login
    (run / "b.json").write_text("{}")
    assert go() == 1


def test_sign_ins_are_asked_before_any_capture(world, capsys):
    run, go = world
    os.remove(run / "a.json")
    assert go(window="ABSENT") == 3
    assert "SIGN IN" in capsys.readouterr().out


def test_provider_folder_file_gone_or_cut_after_first_sight(tmp_path):
    folder = tmp_path / "dataIBKR"
    folder.mkdir()
    (folder / "statement.xml").write_text("<a>123456</a>")
    (folder / "b.csv").write_text("d,v\n2026-12-24,1\n")
    seen: dict[str, int] = {}
    assert not release_capture.tree_files(tmp_path, ["dataIBKR"], seen)[1]
    os.remove(folder / "statement.xml")
    (folder / "b.csv").write_text("d,v\n")
    bad = release_capture.tree_files(tmp_path, ["dataIBKR"], seen)[1]
    assert sorted(line.split()[0] for line in bad) == ["REMOVED", "SHRANK"]
