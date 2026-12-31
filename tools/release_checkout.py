"""Import first: this checkout's packages win over whatever the interpreter has installed.

A shared virtual environment's editable install points at one source tree; a release run from another
checkout must import its own, in this process and in every child.  ``PYTHONPATH`` comes before the
installed paths only at start-up, so the driver starts itself once more with it.
"""

import os
from pathlib import Path
import subprocess
import sys

_REPO = Path(__file__).resolve().parents[1]
PATHS = [
    str(p) for p in (_REPO, _REPO / "tools", *sorted(_REPO.glob("packages/*/src")))
]

_inherited = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
if not set(PATHS) <= set(_inherited):
    os.environ["PYTHONPATH"] = os.pathsep.join(
        [*PATHS, *(p for p in _inherited if p not in PATHS)]
    )
    if Path(sys.argv[0]).name == "release_driver.py":
        raise SystemExit(subprocess.call([sys.executable, *sys.argv]))
