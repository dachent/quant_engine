"""On PYTHONPATH only in a rehearsal: every Python child installs the write guard at start-up."""

import release_rehearsal  # tools/ is on PYTHONPATH next to this folder (release_rehearsal.enforce)

release_rehearsal.guard_from_env()
