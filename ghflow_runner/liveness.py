"""Classify worker liveness separately from the step outcome (#678).

Three facts are different and the runner used to conflate them:

* **Settled** — the step's own outcome (``succeeded``, ``failed``, ``parked``).
* **Ended** — the session stopped, cleanly or otherwise.
* **Destroyed** — the worker process is proven gone.

A dropped stream or an unreachable host says nothing about the last one. When
contact is lost the worker may still be running and committing (the case that
costs a duplicate worker, or a lost session, on a blind retry), so liveness is
reported as ``unverifiable`` and the caller must look for evidence before it
acts. A terminal signature — the container is gone, the process exited — is
``exited``. A live process or a fresh live-session marker is ``live``.

The classifier is pure text or pure evidence. It never spawns, kills, or reads
the host: the caller passes what it already knows.
"""

import os

LIVE = "live"
EXITED = "exited"
UNVERIFIABLE = "unverifiable"


def pid_alive(pid):
    """Return True when a process with this pid exists on this host.

    Used to decide whether a recorded launch still owns a worker. An
    unreadable or nonsensical pid is ``False``: a record we cannot act on must
    not block a retry.
    """
    try:
        number = int(pid)
    except (TypeError, ValueError):
        return False
    if number <= 0:
        return False
    try:
        os.kill(number, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# Text that proves the worker is gone rather than merely quiet. A container or
# process named as absent cannot be mid-commit.
EXITED_SIGNATURES = (
    "worker exited with status",
    "no container with name or id",
    "is not running",
    "cannot connect to the docker daemon",
    "cannot connect to podman",
)

# Text that means contact was lost with no evidence either way. An SSH drop or
# a refused connection says the transport failed, not that the worker died.
UNVERIFIABLE_SIGNATURES = (
    "connection refused",
    "connection reset",
    "no route to host",
    "host key verification failed",
    "operation timed out",
    "broken pipe",
    "connection closed",
    "ssh: connect",
    "stream",
)


def classify_liveness(info, *, alive=False, marker=None):
    """Return ``{"state", "reason", "evidence"}`` for a failed session.

    ``alive`` is what the caller knows about the worker process: ``True`` when
    it is still running, ``False`` otherwise. ``marker`` is a live-session
    marker payload (``orphan.markers``) this step wrote, or ``None``.

    Precedence: a live process or a marker for this session proves ``live``;
    then a terminal signature proves ``exited``; then a transport signature is
    ``unverifiable``; otherwise the failure is an ordinary task failure and
    liveness is ``exited`` — a process that returned a nonzero status ended.
    """
    if alive:
        return {"state": LIVE, "reason": "the worker process is still running",
                "evidence": "process alive"}
    if marker:
        return {"state": LIVE,
                "reason": "a live-session marker for this step is still present",
                "evidence": f"marker {marker.get('marker') or marker.get('session') or 'present'}"}
    text = str(info or "").lower()
    for signature in EXITED_SIGNATURES:
        if signature in text:
            return {"state": EXITED, "reason": f"the worker is gone ({signature})",
                    "evidence": signature}
    for signature in UNVERIFIABLE_SIGNATURES:
        if signature in text:
            return {"state": UNVERIFIABLE,
                    "reason": f"contact was lost without evidence the worker ended ({signature})",
                    "evidence": signature}
    return {"state": EXITED, "reason": "the session ended in failure",
            "evidence": "no transport signature"}


def recovery_plan(liveness, *, inspected=False):
    """Say what a caller may do next, given a liveness classification.

    ``refuse`` — do not spawn a replacement; a worker for this step may still be
    running. ``retry`` — the worker is gone and nothing it did is in doubt.

    ``inspected`` means the caller looked for a live session (markers and the
    step's worktree) and found none. That is what turns ``unverifiable`` into a
    retry: contact was lost, but nothing is running to duplicate or lose.
    """
    state = (liveness or {}).get("state")
    if state == LIVE:
        return "refuse"
    if state == UNVERIFIABLE:
        return "retry" if inspected else "refuse"
    return "retry"
