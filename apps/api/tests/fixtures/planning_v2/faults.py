"""Task 19F test-only process barrier and fault-injection helpers.

This module is TEST scaffolding only: it exposes no production fault API and
mutates no durable row. The barrier coordinates one independent child process
with the parent exactly at a named boundary:

* every barrier exposes ``reached`` and ``release`` (multiprocessing events);
  a child sets ``reached`` AFTER its durable connection is established and
  IMMEDIATELY BEFORE the real durable commit it is about to perform, then
  pauses on ``release``. The parent only proceeds once every expected child
  has set ``reached`` - so the intended boundary is PROVEN, not assumed from
  sleep-based timing;
* the parent releases the barrier, then joins (or kills) the child;
* the parent kills ONLY the child processes spawned by THIS module
  (:func:`spawn_at_barrier` returns the handle) - never an arbitrary worker;
* the lane URL travels through the child's process environment only
  (:func:`child_env`), never argv, a generated file or the barrier itself.

Children use the ``spawn`` start method: a fresh interpreter that imports the
test module and shares nothing with the parent except the two barrier events.
"""

from __future__ import annotations

import os
from multiprocessing import Process, get_context

#: Name of the process-environment variable carrying the scoped lane URL.
#: The value never appears in argv, a file, or an exception message.
FAULT_LANE_URL_ENV = "OPENSHIP_LANE_URL"


class FaultBarrier:
    """A named boundary one fault child can pause at.

    ``reached`` proves the child arrived just before its real durable commit;
    ``release`` is the parent's gate opening (or, for a death leg, never
    opened before the kill).
    """

    def __init__(self, boundary: str) -> None:
        self.boundary = boundary
        context = get_context("spawn")
        self.reached = context.Event()
        self.release = context.Event()

    def wait_reached(self, timeout: float = 60.0) -> None:
        if not self.reached.wait(timeout):
            raise AssertionError(
                f"no child reached the {self.boundary!r} barrier boundary"
            )

    def reached_boundary(self) -> str:
        return self.boundary

    def release_boundary(self) -> None:
        self.release.set()

    def close(self) -> None:
        self.release.set()
        self.reached.close()
        self.release.close()


def observe_database(url: str) -> str:
    """The database one scoped connection actually lands on (never the URL)."""
    from psycopg import connect

    with connect(url) as connection:
        return connection.execute("SELECT current_database()").fetchone()[0]


def child_env(url: str, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Child environment: the lane URL (and any ids) as process environment only."""
    env = {**os.environ, FAULT_LANE_URL_ENV: url}
    if extra_env:
        env.update(extra_env)
    return env


def spawn_at_barrier(
    entry,
    barrier: FaultBarrier,
    url: str,
    *,
    extra_env: dict[str, str] | None = None,
) -> Process:
    """Spawn one independent child paused at ``barrier``.

    ``entry`` is a module-level function of the calling test module taking
    ``(reached, release)``; the spawn start method means the child shares no
    parent interpreter state. The returned handle is the ONLY process the
    parent may later terminate or kill.
    """
    context = get_context("spawn")
    process = context.Process(
        target=entry,
        args=(barrier.reached, barrier.release),
        env=child_env(url, extra_env),
    )
    process.start()
    return process


def terminate_child(process: Process, timeout: float = 30.0) -> int:
    """Terminate (then, if still alive, kill) ONE child this module started."""
    process.terminate()
    process.join(timeout)
    if process.is_alive():
        process.kill()
        process.join(timeout)
    return process.exitcode
