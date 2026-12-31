import hashlib
import json
from pathlib import Path

import release_second_pass as second


def test_repoint_moves_bundle_paths_and_refreshes_their_pins(tmp_path: Path) -> None:
    old, new = tmp_path / "base-current-1224", tmp_path / "base-current-1224-p2"
    new.mkdir()
    (new / "spec.json").write_bytes(b"rebuilt")
    other = {"path": "x/elsewhere.json", "sha256": "unchanged"}
    config = tmp_path / "pred-spec.json"
    config.write_text(
        json.dumps(
            {
                "plans": [
                    {
                        "path": f"{old.as_posix()}/spec.json",
                        "sha256": "stale",
                        "size_bytes": 1,
                    }
                ],
                "other": other,
            }
        ),
        encoding="utf-8",
    )
    second.repoint(config, old, new)
    value = json.loads(config.read_bytes())
    assert value["plans"][0] == {
        "path": f"{new.as_posix()}/spec.json",
        "sha256": hashlib.sha256(b"rebuilt").hexdigest(),
        "size_bytes": 7,
    }
    assert value["other"] == other


def test_second_pass_config_cuts_each_mode_from_its_plan(tmp_path: Path) -> None:
    first = {"predecessor_bundle": "p", "modes": {"live_only": {"spec_template": "s"}}}
    built = second.rebuild_base(first, {"LIVE_ONLY": tmp_path / "plan"})
    assert built["modes"]["live_only"] == {
        "spec_template": "s",
        "plan_dir": (tmp_path / "plan").as_posix(),
        "authority_template": "p/live_only/base-source/source/interval-authority.json",
    }
