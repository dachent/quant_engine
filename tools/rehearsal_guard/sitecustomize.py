"""On PYTHONPATH only in a rehearsal: every Python child installs the write guard at start-up."""

from pathlib import Path
import sys

sys.path.append(str(Path(__file__).resolve().parents[1]))
import release_rehearsal  # noqa: E402

release_rehearsal.guard_from_env()
