import json
from pathlib import Path

import release_compare as rc


def rules() -> rc.Rules:
    return rc.Rules(json.loads(rc.ALLOWED.read_bytes()))


def write(folder: Path, value: object) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "data.json").write_text(json.dumps(value), encoding="utf-8")


def test_ids_times_paths_and_sizes_are_allowed_but_a_value_is_not(
    tmp_path: Path,
) -> None:
    old = {
        "id": "a" * 64,
        "at": "2026-12-30T11:24:28+00:00",
        "path": "C:/x/y",
        "size_bytes": 1,
        "nav": 10.5,
    }
    new = old | {
        "id": "b" * 64,
        "at": "2026-12-31T01:00:00+00:00",
        "path": "C:/z",
        "size_bytes": 2,
    }
    write(tmp_path / "old", old)
    write(tmp_path / "new", new)
    result = rc.compare_tree(tmp_path / "old", tmp_path / "new", rules())
    assert result["allowed"] == 1 and not result["unexplained"]
    write(tmp_path / "new", new | {"nav": 10.51})
    result = rc.compare_tree(tmp_path / "old", tmp_path / "new", rules())
    assert "$.nav: '10.5' -> '10.51'" in result["unexplained"]["data.json"]


def test_a_missing_file_is_unexplained(tmp_path: Path) -> None:
    write(tmp_path / "old", 1)
    (tmp_path / "new").mkdir()
    result = rc.compare_tree(tmp_path / "old", tmp_path / "new", rules())
    assert result["unexplained"] == {"data.json": ["only published"]}


def test_a_decimal_is_never_taken_for_an_id_and_id_keys_keep_their_values(
    tmp_path: Path,
) -> None:
    write(tmp_path / "old", {"r": "0.431015106442", "a" * 64: 1, "b" * 64: 2})
    write(tmp_path / "new", {"r": "0.431015106443", "c" * 64: 1, "d" * 64: 3})
    found = rc.compare_tree(tmp_path / "old", tmp_path / "new", rules())
    assert found["unexplained"]["data.json"][0] == "2 difference(s)"
