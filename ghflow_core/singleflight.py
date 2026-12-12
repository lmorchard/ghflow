"""One merge authority per repository at a time.

``acquire`` holds an advisory ``flock`` on a per-repo lock file for one merge
operation. When another process already holds the lock, ``acquire`` raises
``SingleFlightHeld`` instead of merging beside it. The operating system
releases the file lock when the holding process exits, so a crash does not
require stale-PID cleanup.

The default lock directory is ``~/.local/state/ghflow/merge-locks``. Set the
``GHFLOW_MERGE_LOCK_DIR`` environment variable, or pass ``lock_dir``, to name
another directory. One lock file per repository keeps a merge train and an
active ``--auto-merge`` burndown from merging the same repo at once.
"""

import json
import os
import time
from pathlib import Path


class SingleFlightHeld(RuntimeError):
    """Raised when another process already holds a repo's merge lock."""


def lock_path(repo, lock_dir=None):
    """Return the lock file path for one repository.

    GitHub logins never contain ``+``, so replacing the repo's ``/`` with ``+``
    gives every repository its own unambiguous file name.
    """
    if lock_dir:
        directory = Path(lock_dir).expanduser()
    else:
        env = os.environ.get("GHFLOW_MERGE_LOCK_DIR")
        if env:
            directory = Path(env).expanduser()
        else:
            directory = Path.home() / ".local/state/ghflow/merge-locks"
    return directory / f"{repo.replace('/', '+')}.lock"


def acquire(repo, operation, *, lock_dir=None):
    """Return the open lock file handle for ``repo``, or raise SingleFlightHeld.

    The caller keeps the handle until the operation ends. Closing the handle,
    or the process exiting, releases the lock. The handle's file records the
    holder for a human: pid, repo, operation, and start time.
    """
    path = lock_path(repo, lock_dir=lock_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fp = open(path, "a+", encoding="utf-8")
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl is not None:
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fp.seek(0)
            holder = fp.read().strip()
            fp.close()
            raise SingleFlightHeld(
                f"Another merge authority already holds the merge lock for {repo} "
                f"at {path}: {holder or 'unknown holder'}")
    fp.seek(0)
    fp.truncate()
    fp.write(json.dumps({
        "pid": os.getpid(),
        "repo": repo,
        "operation": operation,
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }) + "\n")
    fp.flush()
    return fp
