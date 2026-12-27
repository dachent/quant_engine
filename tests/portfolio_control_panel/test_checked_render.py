"""A panel check may reuse an earlier check's render; a build never touches it."""

from __future__ import annotations

import ast
from pathlib import Path

PANEL = Path(__file__).resolve().parents[2] / "tools" / "portfolio_control_panel.py"


def test_only_verify_candidate_uses_the_shared_check_render() -> None:
    tree = ast.parse(PANEL.read_text(encoding="utf-8"))
    users = {
        outer.name
        for outer in tree.body
        if isinstance(outer, ast.FunctionDef)
        for node in ast.walk(outer)
        if isinstance(node, ast.Name) and node.id == "_rendered_files_to_check"
    }
    assert users == {"verify_candidate"}
