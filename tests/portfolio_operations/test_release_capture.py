"""The capture gate: a login is released only when every file is whole and its build passes."""

from __future__ import annotations

import argparse
from concurrent.futures import wait
import json
import os
from pathlib import Path
import runpy
import sys
import threading

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))

import capture_refresh  # noqa: E402
import release_capture  # noqa: E402
import release_capture_commands as capture_cmds  # noqa: E402

REAL_SOURCES = release_capture.load_sources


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
            runner=lambda _argv, _cwd: 1,  # no tool runs here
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


def test_cut_at_a_line_break_fails_against_the_recorded_count(tmp_path):
    (tmp_path / "csv").mkdir()
    (tmp_path / "reports").mkdir()
    (tmp_path / "csv" / "holdings.csv").write_text("d,v\n1,2\n3,4\n")
    (tmp_path / "reports" / "dataset_manifest.csv").write_text(
        "dataset,row_count\nholdings,2\n"
    )
    assert not capture_cmds.count_gaps(tmp_path)
    (tmp_path / "csv" / "holdings.csv").write_text("d,v\n1,2\n")
    assert capture_cmds.count_gaps(tmp_path)[0].startswith("COUNT_MISMATCH rows")


INVENTORY = dict.fromkeys(
    [
        "schwab-balances-054.txt",
        "schwab-balances-293.txt",
        "strategy_11_perf.csv",
        "strategy_22_perf.csv",
        "r2g_22_dm_true.json",
        "book_11_port_summary.html",
    ],
    0,
)


class Parsed(BaseException):
    pass


def test_every_tool_gets_arguments_it_accepts(tmp_path, monkeypatch):
    spec = json.loads(release_capture.CONTRACT.read_bytes())
    sources = REAL_SOURCES(release_capture.CONTRACT, repo_root=release_capture.REPO)
    previous = tmp_path / "previous"
    for source_id, name, text in (
        ("schwab_balances_nav", "r1/x/transactions/manifest.json", "{}"),
        (
            "governed_price_tqqq_shv",
            "r1/prices-a.csv",
            "symbol,date\nTQQQ,2026-10-02\nSHV,2026-10-01\n",
        ),
        (
            "ibkr_flex_history",
            "r1/plan.json",
            '{"expected_account_labels":["aa"],"requests":[{"window_to":"2026-12-24"}]}',
        ),
        ("french_factors", "r1/config.json", "{}"),
        (
            "vtma_volatis_robuxio_models",
            "r1/csv/dashboard_Total_holdings.csv",
            "symbol,quantity,value\nSingle-Index Leveraged In & Out,1,2\n",
        ),
        ("model_vs_actual_audit_input", "r1/capture-manifest.json", "{}"),
        ("grizzlybulls_signals", "r1/capture-manifest.json", "{}"),
    ):
        path = previous / source_id / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    real = argparse.ArgumentParser.parse_args

    def stop_after_parsing(self, *args, **kwargs):
        real(self, *args, **kwargs)
        raise Parsed

    monkeypatch.setattr(argparse.ArgumentParser, "parse_args", stop_after_parsing)
    lock, calls = threading.Lock(), []

    def runner(argv, _cwd):
        with lock, monkeypatch.context() as patch:
            tool = argv[2] if argv[1] == "-m" else argv[1]
            patch.setattr(sys, "argv", [tool, *argv[3 if argv[1] == "-m" else 2 :]])
            run = runpy.run_module if argv[1] == "-m" else runpy.run_path
            with pytest.raises(Parsed):
                run(tool, run_name="__main__")
            calls.append((Path(tool).name, argv))
            if "make-allowlist" in argv:
                Path(argv[argv.index("--out") + 1]).write_text("{}")
        return 0

    owner = tmp_path / "ev" / "owner" / "tt_qsi_series"
    owner.mkdir(parents=True)
    (owner / "Quanta 72.zip").write_text("x")
    for source in sources.values():
        out = tmp_path / "ev" / source.source_id / "2026-12-31-1"
        out.mkdir(parents=True)
        params = capture_cmds.Params(
            spec,
            {"previous_evidence_root": str(previous)},
            "2026-12-31",
            source.source_id,
            source.cdp_port,
            out,
            tmp_path / "ev",
            INVENTORY,
        )
        assert capture_cmds.capture(params, runner) == "", source.source_id
    said = [" ".join(argv[1:]) for _, argv in calls]
    for part in (
        "--first-day 2026-12-25 --last-day 2026-12-31",
        "--label aa",
        "--accounts 054,293",
        "--book 11 --page-record",
        "designer_model:22",
        "book_port_summary:11",
        "--start 2026-10-01 --end 2026-12-31",
        "run --full --cutoff 2027-01-01",
        "--run-id schwab-20261231",
    ):
        assert any(
            part in line.replace("--page-record --book 11", "--book 11 --page-record")
            for line in said
        ), part
    assert len(calls) == 23
    funds = next((tmp_path / "ev/_work").rglob("funds.json")).read_text()
    assert "fund/details/Single-Index%20Leveraged%20In%20%26%20Out" in funds
    build = spec["builds"]
    for login, source_id in (
        ("SCHWAB", "schwab_balances_nav"),
        ("PORTFOLIO123", "p123_model_live"),
    ):
        run = tmp_path / "ev/schwab_balances_nav/r1/schwab-x/raw/holdings.v2.json"
        run.parent.mkdir(parents=True, exist_ok=True)
        run.write_text("{}")
        (tmp_path / "ev/_work/schwab_balances_nav/a/crosswalk.json").parent.mkdir(
            parents=True, exist_ok=True
        )
        (tmp_path / "ev/_work/schwab_balances_nav/a/crosswalk.json").write_text("{}")
        kept = tmp_path / "world/kept/dataSchwab/source-runs/refresh-20261224"
        kept.mkdir(parents=True, exist_ok=True)
        params = capture_cmds.Params(
            spec,
            {"captures": str(tmp_path / "cap"), "previous_schwab_refresh": str(kept)},
            "2026-12-31",
            source_id,
            9334,
            tmp_path / "ev" / source_id / "compose",
            tmp_path / "ev",
            {},
        )
        assert capture_cmds.compose(params, build[login]["compose"], runner) == ""
    assert [name for name, _ in calls[-2:]] == [
        "schwab_release_spec.py",
        "p123_book_identity_check.py",
    ]


def test_a_new_download_moves_the_old_one_aside(tmp_path):
    spec = {"place": {"q": [["csv/*", "quantbase"]]}, "place_one": ["q"]}
    for name in ("one", "two"):
        out = tmp_path / name
        (out / "csv" / name).mkdir(parents=True)
        (out / "csv" / name / "a.csv").write_text("x")
        params = capture_cmds.Params(
            spec, {}, "2026-12-31", "q", None, out, tmp_path, {}
        )
        capture_cmds.place(params, tmp_path / "captures")
    assert [p.name for p in (tmp_path / "captures/quantbase").iterdir()] == ["two"]
    assert list((tmp_path / "captures/_superseded").rglob("a.csv"))


def test_sites_run_in_parallel_and_waiting_sessions_are_kept_alive(
    tmp_path, monkeypatch
):
    sources = REAL_SOURCES(release_capture.CONTRACT, repo_root=release_capture.REPO)
    two = {
        k: sources[k].__class__(**{**sources[k].__dict__, "items": ()})
        for k in ("john_hancock_nav", "composer_balance")
    }
    monkeypatch.setattr(release_capture, "load_sources", lambda *_a, **_k: two)
    inventory = tmp_path / "inventory.json"
    inventory.write_text(json.dumps({k: {"page.txt": 0} for k in two}))
    monkeypatch.setattr(
        release_capture.capture_required_list, "check", lambda _root: inventory
    )
    both = threading.Barrier(2, timeout=20)  # breaks if the sites run one by one
    touched = threading.Event()

    def runner(argv, _cwd):
        if "touch" in argv:
            touched.set()
            return 0
        both.wait()
        source = argv[argv.index("--source") + 1]
        if source == "composer_balance":
            assert touched.wait(20)  # john_hancock is done and waiting
        out = Path(argv[argv.index("--out") + 1])
        out.mkdir()
        (out / "page.txt").write_text(source)
        return 0

    config = {
        "world": str(tmp_path / "world"),
        "evidence_root": str(tmp_path / "ev"),
        "capture_keepalive_seconds": 0.05,
    }
    build = dict(data_root=tmp_path, window_state=lambda _s: "OK", runner=runner)
    # john_hancock stays unreleased until composer finishes, so it is the one touched
    monkeypatch.setattr(release_capture, "as_completed", lambda jobs: wait(jobs).done)
    assert release_capture.session(config, "2026-12-31", **build) == 0
    assert release_capture.session(config, "2026-12-31", **build) == 0  # nothing again
