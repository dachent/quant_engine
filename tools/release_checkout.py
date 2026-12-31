"""Import first: this checkout's packages win over whatever the interpreter has installed.

A shared virtual environment's editable install points at one source tree; a release run from another
checkout must import its own, in this process and in every child.
"""

import os
from pathlib import Path
import sys

_REPO = Path(__file__).resolve().parents[1]
PATHS = [
    str(p) for p in (_REPO, _REPO / "tools", *sorted(_REPO.glob("packages/*/src")))
]

sys.path[:0] = PATHS
_inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
os.environ["PYTHONPATH"] = os.pathsep.join(
    [*PATHS, *(p for p in _inherited if p not in PATHS)]
)
