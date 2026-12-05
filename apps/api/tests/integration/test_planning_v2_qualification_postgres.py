"""Task 19F - PostgreSQL faults, publication races and enforced restore.

Every leg runs on real PostgreSQL inside one test-owned schema
(:func:`tests.fixtures.planning_v2.pg_scope.open_pg_scope`). Fault
coordination is the TEST-ONLY :class:`tests.fixtures.planning_v2.faults.FaultBarrier`:
an INDEPENDENT child process pauses on the barrier immediately before a REAL
durable commit, the parent opens the boundary only after every expected child
has set ``reached``, and the parent kills ONLY the child processes started
here - never an arbitrary server process. Lane URLs and durable ids travel
through the CHILD process environment only, never argv, files or the barrier.

Legs: two process owners racing one accepted lineage; expiry, cancellation
and archive fences refusing writes across BOTH guarded saver write paths
(``put``, ``put_writes``) including writers killed inside their own
transaction; the durable commit boundary rolling back checkpoints, receipts,
event publications, outbox notices and decision rows when a writer dies;
concurrent maintained publication doors minting one outcome per operation;
the maintained exhaustion emitter minting one notice under real contention;
and the enforced restore audit: the real maintenance CLI (a real child)
blocking inconsistent restored sessions before admission refuses them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid as uuid_module
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.checkpoint.postgres import PostgresSaver
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.execution.models import ToolAttempt, ToolOperation
from src.openship.execution.python_publication import (
    publish_python_report,
)
from src.openship.runs.inbox.models import ConversationInboxEntry
from src.openship.runs.models import Run, RunJob
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.admission import (
    SessionAdmissionError,
    admit_session_input,
)
from src.openship.runs.sessions.checkpointer import (
    GuardedPostgresSaver,
    OwnershipError,
)
from src.openship.runs.sessions.eligibility import STATE_VERSION
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.sessions.ownership import SessionOwner
from src.openship.runs.sessions.restore import (
    RESTORE_SUSPENSION_DISPOSITION,
    RESTORE_SUSPENSION_STAGE_KEY,
    RestoreExecutionRefusal,
    ensure_execution_allowed,
    validate_restored_session,
)
from src.openship.runs.task_graph import _emit_repair_exhausted
from src.openship.runs.tasks.models import TaskStepAttempt
from src.openship.runs.tasks.v6_contracts import TaskPlanV2, TaskStepV2
from src.openship.sandboxes.reports import PythonProcessObservationV1
from src.openship.sandboxes.source_versions import SourceVersionRef
from src.openship.workspace.models import Project
from tests.fixtures.planning_v2.faults import (
    FAULT_LANE_URL_ENV,
    FaultBarrier,
    child_environment,
    instrument_write_transaction,
    observe_database,
    terminate_child,
)
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    _sanitize,
    open_pg_scope,
    require_lane,
)

pytestmark = pytest.mark.postgres
HEAD_REVISION = "planning049"
CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
LEASE_LIVE = timedelta(minutes=5)
BASE = datetime(2026, 10, 1, tzinfo=UTC)

#: One fault child re-imports this module; its ids travel in ITS process
#: environment (never argv, never a file, never the barrier itself).
FAULT_IDS_ENV = "OPENSHIP_FAULT_IDS"

#: ``spawn`` children re-import this module by path: the apps/api root must
#: be importable inside the child interpreter.
API_ROOT = str(Path(__file__).resolve().parents[2])


class LaneRef:
    """Opaque, credential-free fixture handle for one scoped PG lane.

    pytest renders fixture values verbatim into failure reports (the
    ``pg_lane = (...)`` dump mode was observed), so the RAW lane URL must
    never BE a fixture value. This handle carries it in-process only:
    ``__repr__``/``__str__`` name just the owned schema, and consumers
    reach the URL through the ``url()`` accessor inside test frames.
    """

    def __init__(self, url: str, engine, schema: str) -> None:
        self._url = url
        self._engine = engine
        self._schema = schema

    def url(self) -> str:
        return self._url

    def engine(self):
        return self._engine

    def schema(self) -> str:
        return self._schema

    def __repr__(self) -> str:
        return f"<LaneRef owned_schema={self._schema}>"

    __str__ = __repr__


def _assert_credential_free(rendered: str, secret: str) -> None:
    """Absence check raising a FIXED credential-free message.

    Never a rewritten assert: pytest would render the operand's VALUE (which
    is the secret itself when the check trips). ``secret`` lives in-process
    only; in these pins it is always a SYNTHETIC marker, never a real one.
    """
    if secret in rendered or _sanitize(rendered, secret) != rendered:
        raise AssertionError("credential-bearing render detected")


def _assert_no_credential_shape(text: str) -> None:
    """Shape check with a FIXED credential-free message (no operand render)."""
    if "://" in text or "@" in text:
        raise AssertionError("credential-shaped text in a rendered fixture value")


def _child_ids() -> dict[str, str]:
    return json.loads(os.environ[FAULT_IDS_ENV])


def _attest_child_lane(ids: dict[str, str]) -> None:
    """Inside a spawned child: the lane identity its OWN connection lands on.

    The child connects through the scoped lane URL and reads back
    ``current_database()`` plus ``current_schemas(false)``: the test database
    and the one owned ``planning_v2_test_<32 hex>`` schema must be exactly
    what the parent opened - no shared-schema fallback is possible. Only
    these values are checked; the URL itself never leaves the environment.
    """
    observed = observe_database(os.environ[FAULT_LANE_URL_ENV])
    assert observed == {
        "database": "openship_test",
        "schemas": [ids["schema"]],
    }, observed


def _render_failure_excerpt(
    returncode: int, stdout: str, stderr: str, lane_url: str
) -> str:
    """Render a subprocess failure WITHOUT any credential-bearing text.

    Raw child streams may echo the scoped lane URL, so an assertion message
    must carry ONLY sanitized excerpts - through the EXISTING secret-handling
    helper :func:`tests.fixtures.planning_v2.pg_scope._sanitize`, never a
    hand-written redaction path and never the raw stream itself.
    """
    return (
        f"child exit {returncode}; "
        f"stdout={_sanitize(stdout, lane_url)[:400]!r}; "
        f"stderr={_sanitize(stderr, lane_url)[:400]!r}"
    )


def expect_child_fields(
    child,
    lane,
    *,
    expected_returncode: int,
    blocked_sessions: int | None = None,
    session_ids: dict[str, str] | None = None,
    classes: dict[str, list[str]] | None = None,
    checkpoint_refs: dict[str, list[str]] | None = None,
    artifact_refs: dict[str, list[tuple[str, str, int, str]]] | None = None,
    unavailable: int | None = None,
) -> None:
    """K2 validation boundary pytest CANNOT rewrite.

    EVERY comparison of child-derived data (lists, tuples, classes, refs,
    counts) lives HERE; a mismatch raises AssertionError whose message is the
    FIXED credential-free render from :func:`_render_failure_excerpt`
    (sanitized via the EXISTING ``pg_scope._sanitize``). Tests CALL this
    helper instead of using ``assert`` on child-derived operands, so pytest's
    assertion rewriting has no child-derived operand to display. Additionally,
    pytest's failure output dumps the LOCAL VARIABLES of the frame that
    raised: before each raise the marker-bearing frame locals (child, parsed
    payload, loop values, the lane handle) are DELETED so even the frame dump
    carries no child payload; ``message`` holds only the sanitized render.
    """
    got = want = None
    printed = None
    try:
        printed = json.loads(child.stdout)
    except (ValueError, TypeError):
        message = (
            "child stdout is not JSON; "
            f"{_render_failure_excerpt(child.returncode, child.stdout, child.stderr, lane.url())}"
        )
        del child, printed, lane, got, want
        raise AssertionError(message) from None
    if child.returncode != expected_returncode or not child.stdout.strip():
        message = (
            "child exit/stream contract failed; "
            f"{_render_failure_excerpt(child.returncode, child.stdout, child.stderr, lane.url())}"
        )
        del child, printed, lane, got, want
        raise AssertionError(message) from None
    mismatches: list[str] = []
    if blocked_sessions is not None and int(printed["blocked_sessions"]) != blocked_sessions:
        mismatches.append("blocked_sessions")
    entry_by_id = {str(entry["session_id"]): entry for entry in printed["sessions"]}
    for key, want in (classes or {}).items():
        got = sorted(str(value) for value in entry_by_id[session_ids[key]]["report_classes"])
        if got != sorted(str(value) for value in want):
            mismatches.append(f"classes[{key}]")
    for key, want in (checkpoint_refs or {}).items():
        got = sorted(str(value) for value in entry_by_id[session_ids[key]]["missing_checkpoint_refs"])
        if got != sorted(str(value) for value in want):
            mismatches.append(f"checkpoint_refs[{key}]")
    for key, want in (artifact_refs or {}).items():
        got = sorted(
            (str(ref["id"]), str(ref["sha256"]), int(ref["size_bytes"]), str(ref["media_type"]))
            for ref in entry_by_id[session_ids[key]]["missing_artifact_refs"]
        )
        if got != sorted(
            (str(rid), str(rdigest), int(rsize), str(rmedia)) for (rid, rdigest, rsize, rmedia) in want
        ):
            mismatches.append(f"artifact_refs[{key}]")
    if unavailable is not None and int(printed["report"]["unavailable"]) != unavailable:
        mismatches.append("unavailable")
    if mismatches:
        message = (
            f"child payload mismatch: {','.join(sorted(mismatches))}; "
            f"{_render_failure_excerpt(child.returncode, child.stdout, child.stderr, lane.url())}"
        )
        del child, printed, entry_by_id, lane, got, want
        raise AssertionError(message) from None


def _child_entry_guard(reached, release, entry) -> None:
    """Spawn-wrapper: an UNHANDLED child crash prints only a fixed summary.

    Child streams are inherited (and pytest may later render captured stderr
    into a failure message), so an unhandled exception must never surface a
    traceback that could echo credential-bearing values; the parent legs
    assert structured fields (exitcode, durable DB rows), never raw stderr.
    """
    try:
        entry(reached, release)
    except BaseException as error:  # noqa: BLE001 - payload never propagated.
        # The ORIGINAL exception object is never propagated: a SystemExit
        # payload need not be an int and may carry values, so only a
        # NORMALIZED integer exit code survives this boundary and crash
        # diagnostics are the fixed credential-free summary only.
        code = error.code if isinstance(getattr(error, "code", None), int) else 3
        if not isinstance(error, SystemExit):
            print("fault child died: credential-free summary", file=sys.stderr)
        raise SystemExit(code)


def _spawn_at(
    barrier: FaultBarrier,
    entry,
    url: str,
    ids: dict[str, str],
    extra_env: dict[str, str] | None = None,
):
    """Spawn one fault child; its environment is scoped to the spawn only.

    The lane URL and durable ids live ONLY in the child's process
    environment (never argv, files or the barrier): the ``spawn`` start
    method snapshots the current environment at launch. Each child gets
    its OWN arrival event from the barrier, and the parent's environment
    (including ``PYTHONPATH`` and any sandbox pins) is restored when the
    scope exits, so a fault leg can never contaminate a later test.
    """
    from multiprocessing import get_context

    # Fixture dicts carry durable IDS only - the lane URL travels via the
    # child environment, never inside a fixture value. Checked by a helper
    # with a FIXED message so a trip can never render the URL.
    for value in ids.values():
        _assert_credential_free(value, url)
    arrival = barrier.arrival()
    with child_environment(
        url, ids=ids, extra_env={"PYTHONPATH": API_ROOT, **(extra_env or {})}
    ):
        process = get_context("spawn").Process(
            target=_child_entry_guard, args=(arrival, barrier.release, entry)
        )
        process.start()
    return process


def _thread_config(thread_id: str, checkpoint_id: str | None = None) -> dict:
    configurable = {"thread_id": thread_id, "checkpoint_ns": ""}
    if checkpoint_id is not None:
        configurable["checkpoint_id"] = checkpoint_id
    return {"configurable": configurable}


def _checkpoint(value: str, checkpoint_id: str) -> dict:
    checkpoint = empty_checkpoint()
    checkpoint.update(
        id=checkpoint_id,
        channel_values={"state": {"thread_value": value}},
        channel_versions={"state": "1"},
        versions_seen={},
    )
    return checkpoint


def _guarded_writer(lane, session_id: str, epoch: int, run_id: str, fence: int):
    """K1: takes the OPAQUE LaneRef handle, never the URL string - the URL is
    materialized INSIDE this frame at the connect site only."""
    conn = psycopg.connect(lane.url(), autocommit=True)
    owner = SessionOwner(
        uuid_module.UUID(session_id), epoch, uuid_module.UUID(run_id), fence
    )
    saver = GuardedPostgresSaver(conn, owner=owner)
    saver.setup()
    return conn, owner, saver


def _publish_thread_checkpoint(
    lane,
    session_id: str,
    run_id: str,
    fence: int,
    checkpoint_id: str,
    value: str,
    parent: str | None = None,
) -> None:
    """One guarded parent write establishing an accepted head (under ``parent``).

    K1: takes the OPAQUE LaneRef handle; ``.url()`` is called only inside the
    helper's connect path - parent test paths never pass the URL itself.
    """
    conn, _owner, saver = _guarded_writer(lane, session_id, 1, run_id, fence)
    try:
        saver.put(
            _thread_config(session_id, parent),
            _checkpoint(value, checkpoint_id),
            {},
            {"state": "1"},
        )
    finally:
        conn.close()


def _lane_counts(conn, session_id: str) -> dict:
    counts = {
        table: conn.execute(
            f"SELECT count(*) FROM {table} WHERE thread_id = %s", (session_id,)
        ).fetchone()[0]
        for table in CHECKPOINT_TABLES
    }
    counts["receipts"] = conn.execute(
        "SELECT count(*) FROM session_checkpoint_receipts WHERE session_id = %s",
        (session_id,),
    ).fetchone()[0]
    counts["head_id"], counts["head_checkpoint"], counts["state_version"] = conn.execute(
        "SELECT accepted_head_id, accepted_checkpoint_id, state_version "
        "FROM conversation_sessions WHERE id = %s",
        (session_id,),
    ).fetchone()
    counts["epoch"], counts["frontier"] = conn.execute(
        "SELECT epoch, input_frontier FROM conversation_sessions WHERE id = %s",
        (session_id,),
    ).fetchone()
    return counts


def _lane_events_and_notices(conn, conversation_id: str) -> dict:
    return {
        "events": conn.execute(
            "SELECT count(*) FROM events WHERE conversation_id = %s",
            (conversation_id,),
        ).fetchone()[0],
        "outbox": conn.execute(
            "SELECT count(*) FROM outbox WHERE conversation_id = %s",
            (conversation_id,),
        ).fetchone()[0],
    }


@pytest.fixture(scope="module")
def pg_lane(tmp_path_factory):
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    work = tmp_path_factory.mktemp("planning-v2-qualification")
    with open_pg_scope(os.environ.get("TEST_POSTGRES_URL", ""), workdir=work) as scope:
        with scope.engine.connect() as connection:
            stamped = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar_one()
        assert stamped == HEAD_REVISION, stamped
        yield LaneRef(scope.database_url, scope.engine, scope.schema)


@pytest.fixture
def live_lane(pg_lane):
    """One ACTIVE v6 session owning one live fenced run (guarded writes accept)."""
    engine, schema = pg_lane.engine(), pg_lane.schema()
    suffix = uuid_module.uuid4().hex[:12]
    with Session(engine, expire_on_commit=False) as db:
        user = User(
            username=f"qualified_{suffix}",
            email=f"qualified_{suffix}@example.test",
            password_hash="test-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"qualified {suffix}")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="qualified lane"
        )
        db.add(conversation)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            graph_version=6,
            fence=1,
        )
        db.add(run)
        db.flush()
        session = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=STATE_VERSION,
            status="active",
            owner_run_id=run.id,
            owner_fence=1,
        )
        db.add(session)
        db.flush()
        run.session_id = session.id
        db.add(
            RunJob(
                run_id=run.id,
                fence=1,
                owner_id="qualified-writer",
                lease_until=datetime.now(UTC) + LEASE_LIVE,
            )
        )
        db.commit()
        return {
            "url": pg_lane,
            "schema": schema,
            "session_id": str(session.id),
            "run_id": str(run.id),
            "conversation_id": str(conversation.id),
            "project_id": str(project.id),
            "user_id": str(user.id),
        }


def _install_fence(conn, scenario: str, table: str, *, pause: bool) -> None:
    """One maintained-shape fence mutation at the writer's INSERT boundary."""
    mutation = {
        "expire": """
            UPDATE run_jobs SET lease_until = clock_timestamp() - interval '1 second'
              WHERE run_id = (SELECT owner_run_id FROM conversation_sessions
                              WHERE id = NEW.thread_id::uuid);
        """,
        "cancel": """
            UPDATE runs SET status = 'cancelled'
              WHERE id = (SELECT owner_run_id FROM conversation_sessions
                          WHERE id = NEW.thread_id::uuid);
        """,
        "archive": """
            UPDATE conversations SET archived_at = clock_timestamp()
              WHERE id = (SELECT conversation_id FROM conversation_sessions
                          WHERE id = NEW.thread_id::uuid);
        """,
    }[scenario]
    pause_statement = "sink := (SELECT 1 FROM pg_sleep(2));" if pause else ""
    conn.execute(
        f"""
        CREATE FUNCTION qualify_fence_{scenario}() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
          sink integer;
        BEGIN
          {mutation}
          {pause_statement}
          RETURN NEW;
        END $$;
        """
    )
    conn.execute(
        f"CREATE TRIGGER qualify_fence_{scenario} BEFORE INSERT ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION qualify_fence_{scenario}()"
    )


@pytest.fixture(autouse=True)
def remove_qualification_triggers(pg_lane):
    with psycopg.connect(pg_lane.url(), autocommit=True) as conn:
        for scenario in ("expire", "cancel", "archive", "boundary"):
            conn.execute(
                f"DROP FUNCTION IF EXISTS qualify_fence_{scenario}() CASCADE"
            )
        conn.execute("DROP FUNCTION IF EXISTS qualify_boundary() CASCADE")


def _child_fault_writer(reached, release) -> None:
    """Child guarded writer; ``pause=inside`` pauses with its transaction OPEN.

    In the classic mode the child arrives at the barrier immediately BEFORE
    its write; in the instrumented mode (test-only override of the guarded
    saver's ``_write_transaction`` in THIS interpreter) the child's arrival
    fires AFTER the durable mutation landed but BEFORE the commit - so the
    parent knows the child is paused INSIDE the open transaction, and
    killing it proves PostgreSQL aborts work in progress, not a child that
    never issued the write.
    """
    ids = _child_ids()
    url = os.environ[FAULT_LANE_URL_ENV]
    _attest_child_lane(ids)
    conn = psycopg.connect(url, autocommit=True)
    owner = SessionOwner(
        uuid_module.UUID(ids["session"]),
        int(ids["epoch"]),
        uuid_module.UUID(ids["run"]),
        int(ids["fence"]),
    )
    saver = GuardedPostgresSaver(conn, owner=owner)
    saver.setup()
    config = _thread_config(ids["session"], ids.get("target_checkpoint_id"))
    checkpoint = _checkpoint(ids["value"], ids["new_checkpoint_id"])

    def perform() -> None:
        if ids["path"] == "put":
            saver.put(config, checkpoint, {}, {"state": "1"})
        else:
            saver.put_writes(config, [(ids["write_key"], ids["value"])], ids["new_checkpoint_id"])

    try:
        if ids.get("pause") == "inside":
            instrument_write_transaction(saver, reached, release)
        else:
            reached.set()
            release.wait(120)
        perform()
    except OwnershipError:
        if ids["expect"] != "refuse":
            raise
    else:
        if ids["expect"] != "accept":
            raise AssertionError(f"the {ids['expect']} outcome did not happen")
    finally:
        conn.close()


def test_one_accepted_lineage_survives_process_owner_race(pg_lane, live_lane):
    """Two child owners race one accepted head; exactly one lineage lands.

    The session is durably re-owned to a successor run BEFORE the children
    start: the stale owner's guarded ``put`` must refuse while the successor
    commits - so ONE accepted lineage survives the race on PostgreSQL.
    """
    lane = live_lane
    accepted = uuid_module.uuid4().hex[:32]
    _publish_thread_checkpoint(
        lane["url"], lane["session_id"], lane["run_id"], 1, accepted, "accepted"
    )
    successor_run = uuid_module.uuid4()
    with psycopg.connect(lane["url"].url(), autocommit=True) as conn:
        conn.execute(
            "UPDATE runs SET status='stale' WHERE id = %s", (lane["run_id"],)
        )
        conn.execute(
            "INSERT INTO runs (id, conversation_id, project_id, session_id, status, kind, graph_version, fence)"
            " VALUES (%(id)s, %(conversation)s, %(project)s, %(session)s, 'running', 'chat', 6, 2)",
            {
                "id": successor_run,
                "conversation": lane["conversation_id"],
                "project": lane["project_id"],
                "session": lane["session_id"],
            },
        )
        conn.execute(
            "INSERT INTO run_jobs (id, run_id, fence, owner_id, lease_until)"
            " VALUES (%s, %s, 2, 'successor-writer', %s)",
            (uuid_module.uuid4(), successor_run, datetime.now(UTC) + LEASE_LIVE),
        )
        conn.execute(
            "UPDATE conversation_sessions SET owner_run_id=%s, owner_fence=2 WHERE id=%s",
            (successor_run, lane["session_id"]),
        )
        before = _lane_counts(conn, lane["session_id"])
    assert before["receipts"] == 1, before
    assert before["checkpoints"] == 1, before

    successor_head = uuid_module.uuid4().hex[:32]
    barrier_stale = FaultBarrier("stale-owner-lineage")
    barrier_successor = FaultBarrier("successor-lineage")
    stale = _spawn_at(
        barrier_stale,
        _child_fault_writer,
        lane["url"].url(),
        {
            "session": lane["session_id"],
            "schema": lane["schema"],
            "epoch": "1",
            "run": lane["run_id"],
            "fence": "1",
            "path": "put",
            "value": "stale",
            "new_checkpoint_id": uuid_module.uuid4().hex[:32],
            "target_checkpoint_id": accepted,
            "write_key": "race-write",
            "expect": "refuse",
        },
    )
    successor = _spawn_at(
        barrier_successor,
        _child_fault_writer,
        lane["url"].url(),
        {
            "session": lane["session_id"],
            "schema": lane["schema"],
            "epoch": "1",
            "run": str(successor_run),
            "fence": "2",
            "path": "put",
            "value": "successor",
            "new_checkpoint_id": successor_head,
            "target_checkpoint_id": accepted,
            "write_key": "race-write",
            "expect": "accept",
        },
    )
    barrier_stale.wait_all_reached(timeout=90)
    barrier_successor.wait_all_reached(timeout=90)
    barrier_stale.release_boundary()
    barrier_successor.release_boundary()
    stale.join(120)
    successor.join(120)
    assert stale.exitcode == 0, stale.exitcode  # its refusal assert passed
    assert successor.exitcode == 0, successor.exitcode

    with psycopg.connect(lane["url"].url()) as conn:
        after = _lane_counts(conn, lane["session_id"])
    # Exactly one accepted lineage survived: the original head plus ONE write.
    assert after["checkpoints"] == 2, after
    assert after["receipts"] == 2, after
    assert after["head_checkpoint"] == successor_head, after
    assert after["state_version"] == before["state_version"], after
    assert after["head_id"] != before["head_id"], after


@pytest.mark.parametrize(
    ("scenario", "saver_path", "kill_writer"),
    (
        ("expire", "put", False),
        ("expire", "put_writes", False),
        ("cancel", "put", False),
        ("cancel", "put_writes", False),
        ("archive", "put", False),
        ("archive", "put_writes", True),
        ("cancel", "put_writes", True),
        ("expire", "put", True),
    ),
    ids=(
        "expire-refuses-put",
        "expire-refuses-put-writes",
        "cancel-refuses-put",
        "cancel-refuses-put-writes",
        "archive-refuses-put",
        "archive-killed-writer-put-writes",
        "cancel-killed-writer-put-writes",
        "expire-killed-writer-put",
    ),
)
def test_fences_and_process_death_refuse_both_saver_paths(live_lane, scenario, saver_path, kill_writer):
    """Fence mutations inside the guarded transaction roll the write back.

    The child reaches the barrier immediately before its durable commit; the
    trigger mutates the fenced row at the writer's own INSERT, and either the
    guard's mid-transaction re-read refuses (``OwnershipError`` in the child)
    or the writer process is KILLED inside the transaction - either way
    NOTHING persists: no checkpoint or pending-write rows, no receipt, the
    head trio untouched, and the fenced row (lease, run status, archived_at)
    shows the fence never landed at all.
    """
    lane = live_lane
    table = "checkpoints" if saver_path == "put" else "checkpoint_writes"
    head = uuid_module.uuid4().hex[:32]
    _publish_thread_checkpoint(lane["url"], lane["session_id"], lane["run_id"], 1, head, "accepted")
    with psycopg.connect(lane["url"].url(), autocommit=True) as conn:
        _install_fence(conn, scenario, table, pause=kill_writer)

    new_head = uuid_module.uuid4()
    barrier = FaultBarrier(f"{scenario}-{saver_path}")
    writer = _spawn_at(
        barrier,
        _child_fault_writer,
        lane["url"].url(),
        {
            "session": lane["session_id"],
            "schema": lane["schema"],
            "epoch": "1",
            "run": lane["run_id"],
            "fence": "1",
            "path": saver_path,
            "value": "race",
            "pause": "inside" if kill_writer else "before",
            "new_checkpoint_id": new_head.hex[:32],
            "target_checkpoint_id": head,
            "write_key": "race-write",
            "expect": "refuse",
        },
    )
    barrier.wait_all_reached(timeout=90)
    with psycopg.connect(lane["url"].url(), autocommit=True) as conn:
        before = _lane_counts(conn, lane["session_id"])
    if kill_writer:
        # The instrumented child is PAUSED INSIDE its open transaction
        # (durable mutation landed, commit pending): kill ONLY this child.
        exitcode = terminate_child(writer, timeout=60.0)
        assert exitcode != 0, f"the killed writer exited cleanly: {exitcode}"
    else:
        barrier.release_boundary()
        writer.join(120)
        assert writer.exitcode == 0, writer.exitcode  # refusal assert passed
    with psycopg.connect(lane["url"].url()) as conn:
        after = _lane_counts(conn, lane["session_id"])
        # The rows the killed child wrote are ABSENT, not just uncounted.
        child_new_rows = conn.execute(
            f"SELECT count(*) FROM {table} WHERE thread_id = %s AND "
            + ("checkpoint_id" if saver_path == "put" else "task_id")
            + " = %s",
            (lane["session_id"], new_head.hex[:32]),
        ).fetchone()[0]
        if scenario == "expire":
            fenced = conn.execute(
                "SELECT (lease_until - %s) > interval '1 second' FROM run_jobs WHERE run_id = %s",
                (datetime.now(UTC), lane["run_id"]),
            ).fetchone()[0]
        elif scenario == "cancel":
            fenced = conn.execute(
                "SELECT status FROM runs WHERE id = %s", (lane["run_id"],)
            ).fetchone()[0]
        else:
            fenced = conn.execute(
                "SELECT archived_at FROM conversations WHERE id = %s",
                (lane["conversation_id"],),
            ).fetchone()[0]

    assert child_new_rows == 0, child_new_rows
    assert after["checkpoints"] == before["checkpoints"], after
    assert after["checkpoint_writes"] == 0, after
    assert after["receipts"] == before["receipts"], after
    assert (after["head_id"], after["head_checkpoint"], after["state_version"]) == (
        before["head_id"],
        before["head_checkpoint"],
        before["state_version"],
    ), after
    assert after["head_checkpoint"] == head, after
    assert (after["epoch"], after["frontier"]) == (before["epoch"], before["frontier"]), after
    if scenario == "expire":
        assert fenced is True, fenced
    elif scenario == "cancel":
        assert fenced == "running", fenced
    else:
        assert fenced is None, fenced


def _seed_decision_lane(conn, lane: dict, task_id) -> None:
    """One planned v6 task row the durable boundary leg mutates mid-write."""
    conn.execute(
        "INSERT INTO task_records (id, run_id, project_id, conversation_id, initiator_id,"
        " mode, graph_version, current_revision, status, digest, verified_outputs_json)"
        " VALUES (%s, %s, %s, %s, %s, 'auto', 6, 1, 'planned', %s, '[]')",
        (
            task_id,
            lane["run_id"],
            lane["project_id"],
            lane["conversation_id"],
            lane["user_id"],
            "e" * 64,
        ),
    )


def test_writer_death_rolls_back_publications_decisions_and_checkpoints(pg_lane, live_lane):
    """A writer killed at its own commit boundary leaves NO partial durable state.

    The trigger fires at the pending-write INSERT inside the guarded
    transaction: it mutates the decision row, publishes an event moment and
    an outbox notice, then PAUSES inside the transaction; the parent kills
    the writer process. PostgreSQL aborts the orphaned transaction, so the
    checkpoint, the pending write, the head trio, the event, the outbox
    notice and the decision row all stay exactly where they were.
    """
    lane = live_lane
    head = uuid_module.uuid4().hex[:32]
    _publish_thread_checkpoint(lane["url"], lane["session_id"], lane["run_id"], 1, head, "accepted")
    task_id = uuid_module.uuid4()
    event_id = uuid_module.uuid4()
    notice_id = uuid_module.uuid4()
    sequence = 900_001
    child_write_id = uuid_module.uuid4().hex[:32]
    with psycopg.connect(lane["url"].url(), autocommit=True) as conn:
        _seed_decision_lane(conn, lane, task_id)
        conn.execute(
            f"""
            CREATE FUNCTION qualify_boundary() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
              UPDATE task_records SET digest = 'f' || substring(digest from 2)
                WHERE id = '{task_id}'::uuid;
              INSERT INTO events (id, project_id, conversation_id, run_id, sequence, type, payload)
                VALUES ('{event_id}', '{lane["project_id"]}', '{lane["conversation_id"]}',
                        '{lane["run_id"]}', {sequence}, 'boundary.moment', '{{}}');
              INSERT INTO outbox (id, conversation_id, event_id, type, payload, message_id)
                VALUES ('{notice_id}', '{lane["conversation_id"]}', '{event_id}',
                        'boundary.moment', '{{}}', '{uuid_module.uuid4()}');
              PERFORM (SELECT 1 FROM pg_sleep(2));
              RETURN NEW;
            END $$;
            """,
        )
        conn.execute(
            "CREATE TRIGGER qualify_boundary BEFORE INSERT ON checkpoint_writes "
            "FOR EACH ROW EXECUTE FUNCTION qualify_boundary()"
        )
        before = _lane_counts(conn, lane["session_id"])
        before.update(_lane_events_and_notices(conn, lane["conversation_id"]))
        before["decision_digest"] = conn.execute(
            "SELECT digest FROM task_records WHERE id = %s", (task_id,)
        ).fetchone()[0]

    barrier = FaultBarrier("commit-boundary")
    writer = _spawn_at(
        barrier,
        _child_fault_writer,
        lane["url"].url(),
        {
            "session": lane["session_id"],
            "schema": lane["schema"],
            "epoch": "1",
            "run": lane["run_id"],
            "fence": "1",
            "path": "put_writes",
            "value": "boundary",
            "pause": "inside",
            "new_checkpoint_id": child_write_id,
            "target_checkpoint_id": head,
            "write_key": "boundary-write",
            "expect": "accept",
        },
    )
    barrier.wait_all_reached(timeout=90)
    exitcode = terminate_child(writer, timeout=60.0)
    assert exitcode != 0, f"the killed writer exited cleanly: {exitcode}"
    with psycopg.connect(lane["url"].url()) as conn:
        after = _lane_counts(conn, lane["session_id"])
        after.update(_lane_events_and_notices(conn, lane["conversation_id"]))
        after["decision_digest"] = conn.execute(
            "SELECT digest FROM task_records WHERE id = %s", (task_id,)
        ).fetchone()[0]

    assert after["checkpoints"] == before["checkpoints"], after
    assert after["checkpoint_writes"] == 0, after
    assert after["receipts"] == before["receipts"], after
    assert (after["head_id"], after["head_checkpoint"], after["state_version"]) == (
        before["head_id"],
        before["head_checkpoint"],
        before["state_version"],
    ), after
    assert (after["epoch"], after["frontier"]) == (before["epoch"], before["frontier"]), after
    assert after["events"] == before["events"], after
    assert after["outbox"] == before["outbox"], after
    assert after["decision_digest"] == before["decision_digest"], after
    # DURABLE ABSENCE of the rows the killed child tried to insert, pinned
    # by their EXACT ids - not just equal counts.
    with psycopg.connect(lane["url"].url()) as conn:
        absent = conn.execute(
            "SELECT count(*) FROM events WHERE id = %s", (event_id,)
        ).fetchone()[0]
        absent += conn.execute(
            "SELECT count(*) FROM outbox WHERE id = %s", (notice_id,)
        ).fetchone()[0]
        absent += conn.execute(
            "SELECT count(*) FROM checkpoint_writes WHERE thread_id = %s AND task_id = %s",
            (lane["session_id"], child_write_id),
        ).fetchone()[0]
    assert absent == 0, (absent, event_id, notice_id, child_write_id)


def _child_python_publisher(reached, release) -> None:
    """Child running the maintained Python failure door concurrently."""
    ids = _child_ids()
    url = os.environ[FAULT_LANE_URL_ENV]
    from src.openship.artifacts.contracts import ArtifactRef as _ArtifactRef

    engine = create_engine(url)
    claim = Claim(
        run_id=uuid_module.UUID(ids["run"]),
        fence=int(ids["fence"]),
        lease_until=datetime.now(UTC) + LEASE_LIVE,
        worker_id="qualified-publisher",
        user_id=uuid_module.UUID(ids["user"]),
    )
    observation = PythonProcessObservationV1(
        completion_observed=True,
        dispatch_possible=True,
        exit_code=1,
        stderr="KeyError: 'temperature'\n",
    )
    source = SourceVersionRef(
        series_id=uuid_module.UUID(ids["series"]),
        version=1,
        artifact=_ArtifactRef(
            id=uuid_module.UUID(ids["source_artifact"]),
            sha256="1" * 64,
            size_bytes=7,
            media_type="text/x-python",
        ),
        parent_source_id=None,
        originating_operation_id=uuid_module.UUID(ids["operation"]),
        reason_digest="2" * 64,
        source_id=None,
    )
    _attest_child_lane(ids)
    reached.set()
    release.wait(120)
    with Session(engine, expire_on_commit=False) as db:
        result = publish_python_report(
            db,
            claim=claim,
            operation_id=uuid_module.UUID(ids["operation"]),
            observation=observation,
            source=source,
        )
        db.commit()
        published = db.get(ToolOperation, uuid_module.UUID(ids["operation"]))
        assert result.status == "failed", result.status
        assert published.status == "failed", published.status
    # OBSERVATION INSIDE EACH CHILD (neutral): after ITS OWN call, each child
    # reads its own commit and sees the operation terminal EXACTLY ONCE with
    # the door returning 'failed' - a FINAL-STATE view. It identifies neither
    # which child lost, nor that any child observed the other's advance
    # before acting: the P15 real-PG publication race and the 19B lock-
    # boundary contention gate stay OPEN for any such claim.
    with psycopg.connect(url) as conn:
        terminal_rows = conn.execute(
            "SELECT count(*) FROM tool_operations WHERE conversation_id = %s "
            "AND id = %s AND status = 'failed'",
            (ids["conversation"], ids["operation"]),
        ).fetchone()[0]
    assert terminal_rows == 1, terminal_rows


def test_concurrent_python_publication_mints_one_terminal_outcome(pg_lane, live_lane):
    """Two children race one operation; exactly one outcome exists.

    The publication seed is durable (a live claim, one admitted operation and
    its attempt). Both children run the maintained failure door
    concurrently; each child's own post-call read observes exactly one
    terminal outcome for the operation - a FINAL-STATE view that does not
    identify a loser or prove a lock boundary was crossed: exactly one
    outcome event pair and one notice pair exist, and the operation is
    terminal exactly once.
    """
    lane = live_lane
    with psycopg.connect(lane["url"].url(), autocommit=True) as conn:
        conn.execute(
            "UPDATE run_jobs SET owner_id='qualified-publisher', lease_until=%s WHERE run_id = %s",
            (datetime.now(UTC) + LEASE_LIVE, lane["run_id"]),
        )
    operation_id = uuid_module.UUID(uuid_module.uuid4().hex)
    with Session(
        create_engine(lane["url"].url()), expire_on_commit=False
    ) as db:
        operation = ToolOperation(
            id=operation_id,
            run_id=uuid_module.UUID(lane["run_id"]),
            project_id=uuid_module.UUID(lane["project_id"]),
            conversation_id=uuid_module.UUID(lane["conversation_id"]),
            principal_id=uuid_module.UUID(lane["user_id"]),
            logical_call_id="qualified:call:1",
            capability_id="python_execute",
            capability_version="1",
            manifest_digest="a" * 64,
            arguments_json=json.dumps({"source": "raise KeyError('temperature')\n"}),
            arguments_digest="b" * 64,
            request_digest="c" * 64,
            configuration_revision="1",
            execution_bundle_digest="d" * 64,
            status="admitted",
        )
        db.add(operation)
        db.flush()
        db.add(
            ToolAttempt(
                operation_id=operation_id,
                ordinal=1,
                fence=1,
                request_digest="c" * 64,
            )
        )
        db.commit()
    barrier = FaultBarrier("python-publication")
    ids = {
        "run": lane["run_id"],
        "schema": lane["schema"],
        "conversation": lane["conversation_id"],
        "fence": "1",
        "user": lane["user_id"],
        "operation": str(operation_id),
        "series": str(uuid_module.UUID(uuid_module.uuid4().hex)),
        "source_artifact": str(uuid_module.UUID(uuid_module.uuid4().hex)),
    }
    first = _spawn_at(
        barrier,
        _child_python_publisher,
        lane["url"].url(),
        ids,
        extra_env={"SANDBOX_IMAGE": "debian-trixie", "SANDBOX_ENDPOINT": "https://sandbox.invalid"},
    )
    second = _spawn_at(
        barrier,
        _child_python_publisher,
        lane["url"].url(),
        ids,
        extra_env={"SANDBOX_IMAGE": "debian-trixie", "SANDBOX_ENDPOINT": "https://sandbox.invalid"},
    )
    barrier.wait_all_reached(timeout=90)
    barrier.release_boundary()
    first.join(180)
    second.join(180)
    assert first.exitcode == 0, first.exitcode
    assert second.exitcode == 0, second.exitcode

    with psycopg.connect(lane["url"].url()) as conn:
        terminal = conn.execute(
            "SELECT status, result_digest FROM tool_operations WHERE id = %s",
            (str(operation_id),),
        ).fetchone()
        publications = _lane_events_and_notices(conn, lane["conversation_id"])
    assert terminal[0] == "failed", terminal
    # One terminal publication means one ``tool.failed`` moment plus one
    # schema-2 outcome event, each with its notice: exactly four new rows.
    assert publications["events"] == 4, publications
    assert publications["outbox"] == 4, publications

    replay = _child_replay_check(lane, operation_id)
    assert replay["events"] == publications["events"], replay
    assert replay["outbox"] == publications["outbox"], replay


def _child_replay_check(lane: dict, operation_id) -> dict:
    """Post-race: one more publication replay must mint NOTHING new."""
    engine = create_engine(lane["url"].url())
    with Session(engine, expire_on_commit=False) as db:
        claim = Claim(
            run_id=uuid_module.UUID(lane["run_id"]),
            fence=1,
            lease_until=datetime.now(UTC) + LEASE_LIVE,
            worker_id="qualified-publisher",
            user_id=uuid_module.UUID(lane["user_id"]),
        )
        observation = PythonProcessObservationV1(
            completion_observed=True,
            dispatch_possible=True,
            exit_code=1,
            stderr="KeyError: 'temperature'\n",
        )
        source = SourceVersionRef(
            series_id=uuid_module.UUID(uuid_module.uuid4().hex),
            version=1,
            artifact=ArtifactRef(
                id=uuid_module.UUID(uuid_module.uuid4().hex),
                sha256="1" * 64,
                size_bytes=7,
                media_type="text/x-python",
            ),
            parent_source_id=None,
            originating_operation_id=operation_id,
            reason_digest="2" * 64,
            source_id=None,
        )
        result = publish_python_report(
            db,
            claim=claim,
            operation_id=operation_id,
            observation=observation,
            source=source,
        )
        db.commit()
    with psycopg.connect(lane["url"].url()) as conn:
        counts = _lane_events_and_notices(conn, lane["conversation_id"])
    counts["status"] = result.status
    return counts


def _child_exhaustion_notice(reached, release) -> None:
    """Child running the maintained exhaustion emitter concurrently."""
    ids = _child_ids()
    url = os.environ[FAULT_LANE_URL_ENV]
    engine = create_engine(url)
    claim = Claim(
        run_id=uuid_module.UUID(ids["run"]),
        fence=int(ids["fence"]),
        lease_until=datetime.now(UTC) + LEASE_LIVE,
        worker_id="qualified-exhauster",
        user_id=uuid_module.UUID(ids["user"]),
    )

    invocation = SimpleNamespace(
        session_factory=lambda: closing(Session(engine)),
        claim=claim,
    )

    _attest_child_lane(ids)
    reached.set()
    release.wait(120)
    _emit_repair_exhausted(invocation, uuid_module.UUID(ids["task"]))
    # OBSERVATION INSIDE EACH CHILD (neutral): after ITS OWN emit, each child
    # re-reads its own ledger and sees exactly ONE landed notice - a FINAL-
    # STATE view. It does not identify which child acted second or prove
    # either crossed a lock boundary: the 19B lock-boundary contention gate
    # stays OPEN for any loser-identification claim.
    with psycopg.connect(url) as conn:
        landed = conn.execute(
            "SELECT count(*) FROM events WHERE conversation_id = %s "
            "AND type = 'task.repair_exhausted'",
            (ids["conversation"],),
        ).fetchone()[0]
    assert landed == 1, landed


def test_concurrent_exhaustion_mints_one_notice(pg_lane, live_lane):
    """Two exhaustion determinations race one task; one notice is minted.

    The emitter locks the conversation scope and re-reads the landed-event
    ledger under the lock, so both children reaching the same (conversation,
    run) mint exactly one ``task.repair_exhausted`` moment and one notice -
    and the ledger's unique key would refuse a second row even if a dedup
    ever missed.
    """
    lane = live_lane
    task_id = uuid_module.uuid4()
    plan = TaskPlanV2(
        revision=1,
        goal="Qualify the exhaustion notice under process contention.",
        summary="One analysis step keeps the public notice exactly once.",
        steps=(TaskStepV2(id="analysis", title="Analyze the selected data."),),
    )
    with psycopg.connect(lane["url"].url(), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO task_records (id, run_id, project_id, conversation_id, initiator_id,"
            " mode, graph_version, current_revision, status, digest, verified_outputs_json,"
            " call_bindings_json)"
            " VALUES (%s, %s, %s, %s, %s, 'auto', 6, 1, 'running', %s, '[]', '[]')",
            (
                task_id,
                lane["run_id"],
                lane["project_id"],
                lane["conversation_id"],
                lane["user_id"],
                "e" * 64,
            ),
        )
        conn.execute(
            "INSERT INTO task_plans (id, task_id, run_id, revision, digest, status, plan_json)"
            " VALUES (%s, %s, %s, 1, %s, 'validated', %s)",
            (
                uuid_module.uuid4(),
                task_id,
                lane["run_id"],
                "d" * 64,
                plan.model_dump_json(),
            ),
        )
    barrier = FaultBarrier("exhaustion-notice")
    ids = {
        "run": lane["run_id"],
        "schema": lane["schema"],
        "conversation": lane["conversation_id"],
        "fence": "1",
        "user": lane["user_id"],
        "task": str(task_id),
    }
    first = _spawn_at(barrier, _child_exhaustion_notice, lane["url"].url(), ids)
    second = _spawn_at(barrier, _child_exhaustion_notice, lane["url"].url(), ids)
    barrier.wait_all_reached(timeout=90)
    barrier.release_boundary()
    first.join(180)
    second.join(180)
    assert first.exitcode == 0, first.exitcode
    assert second.exitcode == 0, second.exitcode

    with psycopg.connect(lane["url"].url()) as conn:
        notices = conn.execute(
            "SELECT count(*) FROM events WHERE conversation_id = %s AND type = 'task.repair_exhausted'",
            (lane["conversation_id"],),
        ).fetchone()[0]
        paired = conn.execute(
            "SELECT count(*) FROM outbox WHERE event_id IN (SELECT e.id FROM events AS e"
            " WHERE e.conversation_id = %s::uuid AND e.type = 'task.repair_exhausted')",
            (lane["conversation_id"],),
        ).fetchone()[0]
    assert notices == 1, notices
    assert paired == 1, paired


def _restore_pair_lane(pg_lane, tmp_path):
    """One coordinated restore result: a consistent session and a broken one.

    Session ``good`` keeps its accepted head trio, receipt and thread rows;
    session ``broken`` keeps its head trio but its thread row was lost with
    the restore - exactly what the coordinated restore can leave behind.
    """
    engine = pg_lane.engine()
    suffix = uuid_module.uuid4().hex[:12]
    with Session(engine, expire_on_commit=False) as db:
        user = User(
            username=f"restored_{suffix}",
            email=f"restored_{suffix}@example.test",
            password_hash="test-hash",
        )
        db.add(user)
        db.flush()
        rows = {}
        for key in ("good", "broken", "artifact"):
            project = Project(owner_user_id=user.id, name=f"restored {key}")
            db.add(project)
            db.flush()
            conversation = Conversation(
                user_id=user.id, project_id=project.id, title=f"restored {key}"
            )
            db.add(conversation)
            db.flush()
            run = Run(
                conversation_id=conversation.id,
                project_id=project.id,
                status="running",
                graph_version=6,
                fence=1,
            )
            db.add(run)
            db.flush()
            db.add(
                RunJob(
                    run_id=run.id,
                    fence=1,
                    owner_id="qualified-restorer",
                    lease_until=datetime.now(UTC) + LEASE_LIVE,
                )
            )
            db.flush()
            session = ConversationSession(
                conversation_id=conversation.id,
                project_id=project.id,
                epoch=1,
                graph_version=6,
                state_version=STATE_VERSION,
                status="active",
                owner_run_id=run.id,
                owner_fence=1,
            )
            db.add(session)
            db.flush()
            run.session_id = session.id
            rows[key] = {
                "user": str(user.id),
                "project": str(project.id),
                "conversation": str(conversation.id),
                "run": str(run.id),
                "session": str(session.id),
            }
        # The "artifact" session's conversation owns one READY artifact whose
        # bytes the restore left behind: the audit must name its exact public
        # ref as a ``missing_artifact_refs`` finding at the CLI boundary.
        lost_artifact = Artifact(
            project_id=uuid_module.UUID(rows["artifact"]["project"]),
            conversation_id=uuid_module.UUID(rows["artifact"]["conversation"]),
            originating_run_id=uuid_module.UUID(rows["artifact"]["run"]),
            kind="analysis_output",
            media_type="text/plain",
            display_name="restored-report.txt",
            size_bytes=7,
            sha256="4" * 64,
            relative_storage_key="restored/lost-report.txt",
            status="ready",
            source="restoration",
        )
        db.add(lost_artifact)
        db.flush()
        rows["artifact"]["artifact_id"] = str(lost_artifact.id)
        db.commit()
    for key in ("good", "broken", "artifact"):
        restored_head = uuid_module.uuid4().hex[:32]
        rows[key]["restored_head"] = restored_head
        _publish_thread_checkpoint(
            pg_lane, rows[key]["session"], rows[key]["run"], 1, restored_head, "restored"
        )
    with psycopg.connect(pg_lane.url(), autocommit=True) as conn:
        conn.execute(
            "UPDATE conversation_sessions SET status='idle' WHERE id IN (%s, %s, %s)",
            (rows["good"]["session"], rows["broken"]["session"], rows["artifact"]["session"]),
        )
        conn.execute(
            "UPDATE runs SET status='completed' WHERE id IN (%s, %s, %s)",
            (rows["good"]["run"], rows["broken"]["run"], rows["artifact"]["run"]),
        )
        broken = rows["broken"]["session"]
        conn.execute(
            "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id = %s", (broken,)
        ).fetchone()[0]
        for table in CHECKPOINT_TABLES:
            conn.execute(
                f"DELETE FROM {table} WHERE thread_id = %s", (broken,)
            )
    return rows


def test_cli_audit_blocks_inconsistent_restore_before_admission(pg_lane, live_lane, tmp_path):
    """The real maintenance CLI (a real child) enforces the audit at BOTH
    finding classes, and the consistent session stays admissible.

    After a coordinated restore left one session whose thread row is gone and
    one whose ready artifact bytes are lost, the child ``verify-restored``
    command audits every session BEFORE any artifact reconciliation can touch
    a ``ready`` row and COMMITS a suspension for every inconsistent one: it
    exits 2, its OWN printed JSON names both exact public classes, the durable
    sessions are suspended with their audit rows, and the next real admission
    refuses the blocked session with ZERO dispatch delta on the maintained
    task-step-attempt and tool-operation counters - while a real admission
    for the CONSISTENT session PROCEEDS (queued run created, frontier bound).
    """
    engine, schema = pg_lane.engine(), pg_lane.schema()
    rows = _restore_pair_lane(pg_lane, tmp_path)
    artifact_root = tmp_path / "restored-volume"
    storage_id = uuid_module.uuid4()
    store = LocalArtifactStore(artifact_root, storage_id)
    store.initialize()

    with psycopg.connect(pg_lane.url()) as conn:
        good_before = conn.execute(
            "SELECT epoch, accepted_head_id, accepted_checkpoint_id, "
            "accepted_checkpoint_digest, state_version, input_frontier "
            "FROM conversation_sessions WHERE id = %s",
            (rows["good"]["session"],),
        ).fetchone()

    # K2 discipline pinned by the nested proof: the child object is passed to
    # the validation helper in the SAME expression - no test-frame local holds
    # a child-bearing payload at a raise boundary.
    expect_child_fields(
        subprocess.run(
            [
                "uv",
                "run",
                "python",
                "-c",
                (
                    "import os, sys\n"
                    "def _cli_body() -> int:\n"
                "    from psycopg import connect\n"
                "    with connect(os.environ['DATABASE_URL']) as probe:\n"
                "        database = probe.execute('SELECT current_database()').fetchone()[0]\n"
                "        schemas = list(probe.execute('SELECT current_schemas(false)').fetchone()[0])\n"
                "        assert database == 'openship_test', database\n"
                "        assert schemas == [os.environ['OPENSHIP_EXPECTED_SCHEMA']], schemas\n"
                "    from src.openship.artifacts.maintenance import main\n"
                "    return main(['verify-restored'])\n"
                "try:\n"
                "    raise SystemExit(_cli_body())\n"
                "except SystemExit as error:\n"
                "    code = error.code if isinstance(getattr(error, 'code', None), int) else 3\n"
                "    # payload never propagated: only a normalized int code survives\n"
                "    raise SystemExit(code)\n"
                "except BaseException:\n"
                "    print('cli child died: credential-free summary', file=sys.stderr)\n"
                "    raise SystemExit(3)\n"
            ),
        ],
        cwd=API_ROOT,
        env={
            **os.environ,
            "DATABASE_URL": pg_lane.url(),
            "ARTIFACT_ROOT": str(artifact_root),
            "ARTIFACT_STORAGE_ID": str(storage_id),
            "OPENSHIP_EXPECTED_SCHEMA": schema,
        },
        capture_output=True,
        text=True,
                timeout=180,
                check=False,
        ),
        pg_lane,
        expected_returncode=2,
        blocked_sessions=2,
        session_ids={key: rows[key]["session"] for key in ("good", "broken", "artifact")},
        classes={
            "good": [],
            "broken": ["missing_checkpoint_refs"],
            "artifact": ["missing_artifact_refs"],
        },
        checkpoint_refs={"broken": [rows["broken"]["restored_head"]]},
        artifact_refs={
            "artifact": [(rows["artifact"]["artifact_id"], "4" * 64, 7, "text/plain")],
        },
        unavailable=1,
    )

    # The audit retained the CONSISTENT session's exact identity - the named
    # fields epoch, accepted_head_id, accepted_checkpoint_id, accepted_
    # checkpoint_digest, state_version and input_frontier are each compared
    # before vs after the audit (not an unnamed "trio").
    with psycopg.connect(pg_lane.url()) as conn:
        good_mid = conn.execute(
            "SELECT status, epoch, accepted_head_id, accepted_checkpoint_id, "
            "accepted_checkpoint_digest, state_version, input_frontier "
            "FROM conversation_sessions WHERE id = %s",
            (rows["good"]["session"],),
        ).fetchone()
    assert good_mid == ("idle", *good_before), (good_mid, good_before)

    with Session(engine, expire_on_commit=False) as db:
        with PostgresSaver.from_conn_string(pg_lane.url()) as checkpointer:
            broken_report = validate_restored_session(
                db,
                session_id=uuid_module.UUID(rows["broken"]["session"]),
                artifact_store=store,
                checkpointer=checkpointer,
            )
        assert not broken_report.consistent
        assert "missing_checkpoint_refs" in broken_report.report_classes
        with pytest.raises(RestoreExecutionRefusal) as refusal:
            ensure_execution_allowed(broken_report)
        assert refusal.value.code == "missing_checkpoint_refs"

        message_id = uuid_module.uuid4()
        db.add(
            Message(
                id=message_id,
                conversation_id=uuid_module.UUID(rows["broken"]["conversation"]),
                role="user",
                content="resume after the restore",
            )
        )
        db.commit()
        db.add(
            ConversationInboxEntry(
                conversation_id=uuid_module.UUID(rows["broken"]["conversation"]),
                message_id=message_id,
                client_request_id="qualified:resume",
                request_digest="3" * 64,
                sequence=1,
                status="queued",
                request_json="{}",
            )
        )
        db.commit()

        def _dispatch_rows() -> dict:
            return {
                "task_step_attempts": db.query(TaskStepAttempt)
                .filter_by(run_id=uuid_module.UUID(rows["broken"]["run"]))
                .count(),
                "tool_operations": db.query(ToolOperation)
                .filter_by(conversation_id=uuid_module.UUID(rows["broken"]["conversation"]))
                .count(),
            }

        before_dispatch = _dispatch_rows()
        with pytest.raises(SessionAdmissionError):
            admit_session_input(
                db,
                user_id=uuid_module.UUID(rows["broken"]["user"]),
                conversation_id=uuid_module.UUID(rows["broken"]["conversation"]),
                message_id=message_id,
                through_sequence=1,
            )
        db.rollback()
        after_dispatch = _dispatch_rows()
        assert after_dispatch == before_dispatch, (before_dispatch, after_dispatch)
        assert (
            db.query(Run)
            .filter(Run.conversation_id == uuid_module.UUID(rows["broken"]["conversation"]))
            .count()
            == 1
        )
        assert (
            db.query(ConversationInboxEntry)
            .filter_by(conversation_id=uuid_module.UUID(rows["broken"]["conversation"]))
            .count()
            == 1
        )

        # The CONSISTENT restore keeps exact identity and REAL admission
        # PROCEEDS: the session's own extending run is re-queued (one
        # conversation owns one run, so no second lineage is minted) and the
        # frontier is bound.
        good_message_id = uuid_module.uuid4()
        db.add(
            Message(
                id=good_message_id,
                conversation_id=uuid_module.UUID(rows["good"]["conversation"]),
                role="user",
                content="resume the consistent restore",
            )
        )
        db.commit()
        db.add(
            ConversationInboxEntry(
                conversation_id=uuid_module.UUID(rows["good"]["conversation"]),
                message_id=good_message_id,
                client_request_id="qualified:proceed",
                request_digest="4" * 64,
                sequence=1,
                status="queued",
                request_json="{}",
            )
        )
        db.commit()
        admitted_run = admit_session_input(
            db,
            user_id=uuid_module.UUID(rows["good"]["user"]),
            conversation_id=uuid_module.UUID(rows["good"]["conversation"]),
            message_id=good_message_id,
            through_sequence=1,
        )
        db.commit()
        assert admitted_run is not None, "the consistent session must admit"
        assert (
            db.query(Run)
            .filter(Run.conversation_id == uuid_module.UUID(rows["good"]["conversation"]))
            .count()
            == 1
        ), "the resumed conversation keeps its one extending run"

    with psycopg.connect(pg_lane.url()) as conn:
        good_status = conn.execute(
            "SELECT status, epoch, accepted_head_id, accepted_checkpoint_id, "
            "accepted_checkpoint_digest, state_version, input_frontier "
            "FROM conversation_sessions WHERE id = %s",
            (rows["good"]["session"],),
        ).fetchone()
        broken_status = conn.execute(
            "SELECT status, accepted_checkpoint_id FROM conversation_sessions WHERE id = %s",
            (rows["broken"]["session"],),
        ).fetchone()
        artifact_status = conn.execute(
            "SELECT status FROM conversation_sessions WHERE id = %s",
            (rows["artifact"]["session"],),
        ).fetchone()[0]
        audits = {}
        for key in ("broken", "artifact"):
            audits[key] = conn.execute(
                "SELECT count(*) FROM session_stage_records WHERE session_id = %s AND stage_key = %s",
                (rows[key]["session"], RESTORE_SUSPENSION_STAGE_KEY),
            ).fetchone()[0]
        thread_rows = conn.execute(
            "SELECT count(*) FROM checkpoints WHERE thread_id = %s",
            (rows["good"]["session"],),
        ).fetchone()[0]
    assert broken_status[0] == RESTORE_SUSPENSION_DISPOSITION, broken_status
    assert broken_status[1] is not None, broken_status
    assert artifact_status == RESTORE_SUSPENSION_DISPOSITION, artifact_status
    assert audits == {"broken": 1, "artifact": 1}, audits
    # Real admission PROCEEDED: the consistent session resumed (active), and
    # the NAMED identity fields epoch, accepted_head_id, accepted_checkpoint_id,
    # accepted_checkpoint_digest and state_version stayed EXACT while ONLY the
    # frontier advanced (0 -> 1).
    assert good_status[0] == "active", good_status
    assert good_status[1:6] == good_before[0:5], (good_status, good_before)
    assert good_status[6] == good_before[5] + 1, (good_status, good_before)
    assert thread_rows == 1, thread_rows


def test_rendered_child_failure_excerpt_never_carries_the_lane_url():
    """Task 19F H1: the redaction demo runs on a SYNTHETIC secret only.

    The deliberately failing child prints a synthetic URL-shaped secret; the
    module's rendering path must sanitize it, and the absence/idempotence
    checks live in helpers raising FIXED credential-free messages (never a
    rewritten assert whose operand could render the secret).
    """
    synthetic = "postgresql://synthetic-lane-url-for-redaction-proof:obsolete@example.invalid/synth"
    child = subprocess.run(
        [
            "uv",
            "run",
            "python",
            "-c",
            (
                "import os, sys\n"
                "print('the audit child died on', os.environ['DATABASE_URL'])\n"
                "sys.exit(1)\n"
            ),
        ],
        cwd=API_ROOT,
        env={**os.environ, "DATABASE_URL": synthetic},
        capture_output=True,
        text=True,
        timeout=120,
        check=False)
    assert child.returncode == 1
    assert len(child.stdout) > 0  # scalar length - never the raw stream operand
    rendered = _render_failure_excerpt(child.returncode, child.stdout, child.stderr, synthetic)
    # Helpers with FIXED messages - the failing case cannot render the secret:
    _assert_credential_free(rendered, synthetic)
    # Idempotence is safe to pin here: both operands hold SYNTHETIC text only.
    assert _sanitize(rendered, synthetic) == rendered


def test_synthetic_marker_never_reaches_rendered_surfaces():
    """J1: a SYNTHETIC lane marker threaded through the SAME code paths appears
    in NO rendered failure surface - fixture values (LaneRef repr), excerpt
    renders over streams that ECHO the marker, and the guarded CLI-child crash
    summary. Checks run through helpers raising FIXED credential-free messages;
    a real lane secret is never an assertion operand.
    """
    synthetic = "postgresql://synthetic-marker-for-fix4-render-proof:obsolete@example.invalid/synth"
    handle = LaneRef(synthetic, None, "planning_v2_test_" + "0" * 32)
    _assert_credential_free(repr(handle), synthetic)
    _assert_credential_free(str(handle), synthetic)
    _assert_credential_free(repr({"lane": handle}), synthetic)

    # (a) echo-through-the-render-helper, and (b) the guarded CLI-child crash
    # summary (startup INSIDE the guard): both use the marker in child env only.
    child = subprocess.run(
        [
            "uv",
            "run",
            "python",
            "-c",
            (
                "import os, sys\n"
                "def _body() -> int:\n"
                "    print('died on', os.environ['DATABASE_URL'])\n"
                "    raise RuntimeError('probe failure')\n"
                "try:\n"
                "    raise SystemExit(_body())\n"
                "except SystemExit as error:\n"
                "    code = error.code if isinstance(getattr(error, 'code', None), int) else 3\n"
                "    # payload never propagated: only a normalized int code survives\n"
                "    raise SystemExit(code)\n"
                "except BaseException:\n"
                "    print('cli child died: credential-free summary', file=sys.stderr)\n"
                "    raise SystemExit(3)\n"
            ),
        ],
        cwd=API_ROOT,
        env={**os.environ, "DATABASE_URL": synthetic},
        capture_output=True,
        text=True,
        timeout=120,
        check=False)
    assert child.returncode == 3
    assert "credential-free summary" in child.stderr
    # stdout ECHOES the marker; the render is sanitized and idempotent.
    _assert_credential_free(
        _render_failure_excerpt(child.returncode, child.stdout, child.stderr, synthetic),
        synthetic,
    )
    # The crash summary stream itself carries no marker.
    _assert_credential_free(child.stderr, synthetic)


def test_nested_pytest_render_of_validation_failure_is_credential_free(tmp_path):
    """K2 EMPIRICAL proof (not narration): a NESTED pytest subprocess runs a
    DELIBERATELY failing validation case whose child JSON embeds a SYNTHETIC
    marker inside list fields; the marker must appear NOWHERE in the nested
    run's own rendered output - the validation helper raises AssertionError
    with a FIXED sanitized message, and a raised (not rewritten) assertion
    displays no child-derived operand. The real lane URL is never involved.
    """
    synthetic = "postgresql://synthetic-marker-for-nested-render-proof:obsolete@example.invalid/synth"
    nested = tmp_path / "task19f_fix5_nested_validation.py"
    nested.write_text(
        "import os\n"
        "import json\n"
        "import types\n"
        "MARK = os.environ['FIX5_SYNTH_MARKER']\n"
        "from tests.integration.test_planning_v2_qualification_postgres import (\n"
        "    expect_child_fields,\n"
        "    LaneRef,\n"
        ")\n"
        "def test_deliberate_validation_failure():\n"
        "    expect_child_fields(\n"
        "        types.SimpleNamespace(\n"
        "            returncode=2,\n"
        "            stdout=json.dumps({\n"
        "                'blocked_sessions': 3,\n"
        "                'sessions': [{\n"
        "                    'session_id': 'session-good',\n"
        "                    'report_classes': [MARK],\n"
        "                    'missing_checkpoint_refs': [MARK],\n"
        "                    'missing_artifact_refs': [],\n"
        "                }],\n"
        "                'report': {'unavailable': 3},\n"
        "            }),\n"
        "            stderr='',\n"
        "        ),\n"
        "        LaneRef(MARK, None, 'planning_v2_test_' + '0' * 32),\n"
        "        expected_returncode=2,\n"
        "        blocked_sessions=3,\n"
        "        session_ids={'good': 'session-good'},\n"
        "        classes={'good': ['missing_checkpoint_refs']},\n"
        "    )\n"
    )
    run = subprocess.run(
        ["uv", "run", "pytest", "-q", "--noconftest", str(nested)],
        cwd=API_ROOT,
        env={**os.environ, "FIX5_SYNTH_MARKER": synthetic, "PYTHONPATH": API_ROOT},
        capture_output=True,
        text=True,
        timeout=180,
        check=False)
    assert run.returncode == 1  # the nested case fails DELIBERATELY
    rendered = run.stdout + run.stderr
    _assert_credential_free(rendered, synthetic)


def test_lane_fixture_values_render_without_credentials(pg_lane, live_lane):
    """H1: every fixture value pytest can render is a credential-free form.

    Proof runs on SYNTHETIC secrets only - the real lane secret is never an
    assertion operand. The lane fixtures hand out OPAQUE ``LaneRef`` handles
    (``__repr__``/``__str__`` name just the owned schema; the URL is reached
    in-process through ``url()``), and every rendered fixture representation
    is shape-checked by helpers raising FIXED credential-free messages.
    """
    synthetic = "postgresql://synthetic-lane-url-for-redaction-proof:obsolete@example.invalid/synth"
    handle = LaneRef(synthetic, None, "planning_v2_test_" + "0" * 32)
    _assert_credential_free(repr(handle), synthetic)
    _assert_credential_free(str(handle), synthetic)
    _assert_credential_free(repr({"lane": handle}), synthetic)
    # The REAL fixtures: shape-checked representations, operands never rendered.
    for rendered in (repr(pg_lane), str(pg_lane), repr(live_lane)):
        _assert_no_credential_shape(rendered)
    # The handle still carries the exact value for in-process consumers.
    assert handle.url() == synthetic


def test_pending_write_lag_guard_pins_every_accept_reject_boundary(pg_lane, live_lane):
    """Pin every accept/reject boundary of the ONE-STEP lag guard (F1).

    The durable receipt row of the accepted head (``write_digest=''``, read
    FOR UPDATE under the guard) proves the pending-write target is the head's
    OWN parent - exactly one accepted superstep behind the head. This test
    states what the guard code ACTUALLY does at each boundary:

    * legitimate lag: accepted;
    * identical replay (same task identity, same content): returns, mints no
      rows;
    * conflicting replay (same task identity, different content): refused;
    * SECOND, DIFFERENT task identity against the same lagging parent:
      ACCEPTED - parallel pending writes into one superstep are exactly this
      shape (the receipt carries no task column, so the guard cannot pin a
      per-parent pending-write budget; recorded OPEN with an owner, not
      claimed refused);
    * competing owner (foreign run), UNCONFOUNDED: head and the head's own
      receipt row PRESENT, head unchanged, otherwise-admissible target -
      refused by ``_validate_owner`` with the maintained message
      ``run is not the live session owner``;
    * two steps behind the head, WITH the new head's own receipt row present:
      refused;
    * foreign (unrelated) target, with the head's own receipt row present:
      refused (no receipt deletion is in play in that leg);
    * OWN separate leg - head receipt DELETED, so the lag proof is
      unavailable: even the legitimate one-step lag is refused.
    """
    lane = live_lane
    parent = uuid_module.uuid4().hex[:32]
    _publish_thread_checkpoint(lane["url"], lane["session_id"], lane["run_id"], 1, parent, "parent")
    lag_head = uuid_module.uuid4().hex[:32]
    _publish_thread_checkpoint(
        lane["url"], lane["session_id"], lane["run_id"], 1, lag_head, "lag", parent
    )

    def _rows() -> dict:
        with psycopg.connect(lane["url"].url()) as conn:
            return {
                "pending": conn.execute(
                    "SELECT count(*) FROM checkpoint_writes WHERE thread_id = %s",
                    (lane["session_id"],),
                ).fetchone()[0],
                "receipts": conn.execute(
                    "SELECT count(*) FROM session_checkpoint_receipts WHERE session_id = %s",
                    (lane["session_id"],),
                ).fetchone()[0],
            }

    _conn, _owner, saver = _guarded_writer(lane["url"], lane["session_id"], 1, lane["run_id"], 1)
    try:
        assert _rows() == {"pending": 0, "receipts": 2}, _rows()

        # Legitimate one-step lag: accepted, and it lands one pending row.
        saver.put_writes(_thread_config(lane["session_id"], parent), [("ch-a", "a")], "task-a")
        assert _rows() == {"pending": 1, "receipts": 3}, _rows()

        # Identical replay (same task identity, same content): returns quietly.
        saver.put_writes(_thread_config(lane["session_id"], parent), [("ch-a", "a")], "task-a")
        assert _rows() == {"pending": 1, "receipts": 3}, _rows()

        # Conflicting replay of the SAME task identity: refused.
        with pytest.raises(OwnershipError):
            saver.put_writes(
                _thread_config(lane["session_id"], parent), [("ch-a", "conflicting")], "task-a"
            )
        assert _rows() == {"pending": 1, "receipts": 3}, _rows()

        # SECOND, DIFFERENT identity against the same lagging parent: the
        # parallel pending-write fan-in of one superstep - ACCEPTED here
        # (residual recorded OPEN, owner: Task 19F follow-up).
        saver.put_writes(_thread_config(lane["session_id"], parent), [("ch-b", "b")], "task-b")
        assert _rows() == {"pending": 2, "receipts": 4}, _rows()

        # Competing owner (foreign run), UNCONFOUNDED: the head (lag_head) and
        # its OWN receipt row are PRESENT, the head is unchanged, and the
        # target legitimately lags one superstep for the session. The test
        # first INSERTS a foreign run row whose status is 'completed' (never
        # 'running'), then moves the session's ownership pointer to it: the
        # foreign SessionOwner passes the session SELECT but _validate_owner's
        # OWNER check on `runs` - which requires status='running' - fetches
        # None and refuses with the maintained message "run is not the live
        # session owner" (the lag guard is not consulted). The pointer is
        # restored afterwards so later legs keep the real owner.
        foreign_run = uuid_module.uuid4()
        foreign_owner = SessionOwner(uuid_module.UUID(lane["session_id"]), 1, foreign_run, 1)
        with psycopg.connect(lane["url"].url(), autocommit=True) as conn:
            conn.execute(
                "INSERT INTO runs (id, conversation_id, project_id, status) "
                "VALUES (%s, %s, %s, 'completed')",
                (
                    foreign_run,
                    uuid_module.UUID(lane["conversation_id"]),
                    uuid_module.UUID(lane["project_id"]),
                ),
            )
            conn.execute(
                "UPDATE conversation_sessions SET owner_run_id = %s WHERE id = %s",
                (foreign_run, uuid_module.UUID(lane["session_id"])),
            )
            foreign_saver = GuardedPostgresSaver(conn, owner=foreign_owner)
            foreign_saver.setup()
            try:
                with pytest.raises(
                    OwnershipError, match="run is not the live session owner"
                ):
                    foreign_saver.put_writes(
                        _thread_config(lane["session_id"], parent), [("ch-f", "f")], "task-f"
                    )
                assert _rows() == {"pending": 2, "receipts": 4}, _rows()
            finally:
                conn.execute(
                    "UPDATE conversation_sessions SET owner_run_id = %s WHERE id = %s",
                    (uuid_module.UUID(lane["run_id"]), uuid_module.UUID(lane["session_id"])),
                )
                conn.close()

        # Foreign (unrelated) target refused WHILE the head's own receipt row
        # is present: the lag proof exists and names the head's OWN parent,
        # not this target. No receipt deletion is in play in this leg.
        foreign_target = uuid_module.uuid4().hex[:32]
        with pytest.raises(OwnershipError):
            saver.put_writes(
                _thread_config(lane["session_id"], foreign_target),
                [("ch-e", "e")],
                "task-e",
            )
        assert _rows() == {"pending": 2, "receipts": 4}, _rows()

        # Advance the head again: the target is now TWO steps behind AND the
        # new head's own receipt row is PRESENT - the refusal cannot lean on
        # a missing receipt.
        two_behind_head = uuid_module.uuid4().hex[:32]
        _publish_thread_checkpoint(
            lane["url"], lane["session_id"], lane["run_id"], 1, two_behind_head, "two", lag_head
        )
        with pytest.raises(OwnershipError):
            saver.put_writes(
                _thread_config(lane["session_id"], parent), [("ch-c", "c")], "task-c"
            )
        assert _rows() == {"pending": 2, "receipts": 5}, _rows()

        # OWN separate leg: DELETE the head's receipt row so the lag proof is
        # unavailable, and even a legitimate one-step-lag target is refused.
        with psycopg.connect(lane["url"].url(), autocommit=True) as conn:
            conn.execute(
                "DELETE FROM session_checkpoint_receipts WHERE session_id = %s "
                "AND checkpoint_id = %s AND write_digest = ''",
                (lane["session_id"], two_behind_head),
            )
        with pytest.raises(OwnershipError):
            saver.put_writes(
                _thread_config(lane["session_id"], lag_head), [("ch-d", "d")], "task-d"
            )
        assert _rows() == {"pending": 2, "receipts": 4}, _rows()

    finally:
        _conn.close()
