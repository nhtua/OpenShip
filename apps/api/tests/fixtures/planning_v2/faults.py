"""Task 19F test-only process barrier and fault-injection helpers.

TEST scaffolding only: it exposes no production fault API and mutates no
durable row. The barrier coordinates independent child processes with the
parent exactly at a named boundary:

* each child gets its OWN arrival signal (:meth:`FaultBarrier.arrival`) - the
  parent waits for ALL of them (:meth:`wait_all_reached`) before opening the
  boundary, so simultaneous arrival is PROVEN, not assumed from timing;
* for a death leg the signal is set from INSIDE the guarded write transaction
  (:func:`instrument_write_transaction`) after the durable mutation landed and
  before the commit - the pause therefore happens with the transaction OPEN,
  and killing the child proves rollback of work in progress, not of a child
  that never issued the write;
* the parent releases the barrier, then joins (or kills) ONLY the child
  processes started by this module - never an arbitrary worker;
* the lane URL and durable ids travel through the CHILD process environment
  only (:func:`child_environment`), never argv, a generated file or the
  barrier; the parent environment is restored when the scope exits.

Children use the ``spawn`` start method: a fresh interpreter that imports the
test module and shares nothing with the parent except the barrier events.
"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from multiprocessing import get_context

#: Name of the process-environment variable carrying the scoped lane URL.
#: The value never appears in argv, a file, or an exception message.
FAULT_LANE_URL_ENV = "OPENSHIP_LANE_URL"

#: The ``spawn`` child needs the applications root importable; the CALLER
#: passes it through :func:`child_environment` so the parent's own PYTHONPATH
#: is never permanently mutated.
SPAWN_ROOT_ENV = "PYTHONPATH"


class FaultBarrier:
    """A named boundary with one independent arrival signal per child.

    ``arrival()`` hands a fresh event to each child: a shared event would let
    ONE child satisfy the parent's wait while the other has not arrived.
    ``release`` is the parent's gate (opening it lets every paused child
    proceed; a death leg never opens it and kills the paused child instead).
    """

    def __init__(self, boundary: str) -> None:
        self.boundary = boundary
        context = get_context("spawn")
        self.release = context.Event()
        self._arrivals: list = []

    def arrival(self):
        """One fresh arrival signal for the next child of this barrier."""
        event = get_context("spawn").Event()
        self._arrivals.append(event)
        return event

    def wait_all_reached(self, timeout: float = 60.0) -> None:
        if not self._arrivals:
            raise AssertionError("no child was registered at this barrier")
        for event in self._arrivals:
            if not event.wait(timeout):
                raise AssertionError(
                    f"a child never reached the {self.boundary!r} barrier boundary"
                )

    def reached_boundary(self) -> str:
        return self.boundary

    def release_boundary(self) -> None:
        self.release.set()


def instrument_write_transaction(saver, reached, release, *, pause_timeout: float = 120.0) -> None:
    """TEST-ONLY: pause a guarded write with its transaction OPEN and ACKED.

    Re-runs the maintained ``GuardedPostgresSaver._write_transaction`` shape
    (owner validate -> operation -> owner validate -> commit on exit) with the
    child's arrival signal set AFTER ``operation()`` landed its durable
    mutations and BEFORE the context exits its ``conn.transaction()`` - so the
    parent knows the child is paused INSIDE the open transaction, and killing
    that child proves PostgreSQL aborts the work in progress. The product
    code path stays intact: this override lives only in the fixture and only
    inside the child interpreter.
    """
    from psycopg.rows import dict_row

    def transaction(operation):
        with (
            saver._guard_lock,
            saver.conn.transaction(),
            saver.conn.cursor(binary=True, row_factory=dict_row) as cur,
        ):
            saver._active_cursor = cur
            try:
                saver._validate_owner(cur)
                result = operation()
                reached.set()
                if not release.wait(pause_timeout):
                    raise AssertionError(
                        "the parent never opened the in-transaction boundary"
                    )
                saver._validate_owner(cur)
                return result
            finally:
                saver._write_intent = False
                saver._active_cursor = None

    saver._write_transaction = transaction


def observe_database(url: str) -> dict:
    """The database AND schema one scoped connection actually lands on.

    Returns ``{"database": ..., "schemas": [...]}`` - the values only, never
    the URL. Children call this to attest their own lane identity.
    """
    from psycopg import connect

    with connect(url) as connection:
        return {
            "database": connection.execute("SELECT current_database()").fetchone()[0],
            "schemas": list(connection.execute("SELECT current_schemas(false)").fetchone()[0]),
        }


def child_env(url: str, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    """Child environment: the lane URL (and any ids) as process environment only."""
    env = {**os.environ, FAULT_LANE_URL_ENV: url}
    if extra_env:
        env.update(extra_env)
    return env


@contextmanager
def child_environment(
    url: str,
    *,
    ids: dict[str, str] | None = None,
    extra_env: dict[str, str] | None = None,
    ids_env: str = "OPENSHIP_FAULT_IDS",
):
    """Scope the fault child's process environment to the with-block.

    The lane URL, the durable ids and any per-child settings (sandbox pins,
    the import root) are SET for the duration of the block and the parent's
    environment is restored EXACTLY on exit - including ``PYTHONPATH`` - so a
    fault leg can never contaminate a later test.
    """
    touched: dict[str, str | None] = {}

    def _put(name: str, value: str) -> None:
        touched.setdefault(name, os.environ.get(name))
        os.environ[name] = value

    _put(FAULT_LANE_URL_ENV, url)
    if ids is not None:
        _put(ids_env, json.dumps(ids))
    if extra_env:
        for name, value in extra_env.items():
            _put(name, value)
    try:
        yield
    finally:
        # Restore ONLY the keys THIS scope changed - an unrelated concurrent
        # env change is never clobbered by a full environ.clear() sweep.
        for name, previous in touched.items():
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous


def terminate_child(process, timeout: float = 30.0) -> int:
    """Terminate (then, if still alive, kill) ONE child this module started."""
    process.terminate()
    process.join(timeout)
    if process.is_alive():
        process.kill()
        process.join(timeout)
    return process.exitcode
