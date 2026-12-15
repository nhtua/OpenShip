"""Behavioral tests for transactionally fenced conversation checkpoints."""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from threading import Event, Thread

import psycopg
import pytest
from langgraph.checkpoint.base import empty_checkpoint
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.orm import Session

from src.openship.auth.models import User
from src.openship.chat.models import Conversation
from src.openship.runs.models import Run, RunJob
from src.openship.runs.sessions.models import ConversationSession
from src.openship.workspace.models import Project
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    open_pg_scope,
    require_lane,
    scoped_search_path,
)

pytestmark = pytest.mark.postgres
TABLES = (
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
    "session_checkpoint_receipts",
)

#: The installed Alembic head the chain replay stamps into the owned schema:
#: the same pin as ``test_planning_v2_migration_postgres.py``'s
#: ``INSTALLED_HEAD_REVISION`` (Task 1's additive planning048 over Task 19B's
#: planning047, now followed by planning049 (the single-run-per-conversation
#: revision: it drops the per-run message and repair-exhaustion uniqueness
#: indexes and widens the tool-owned artifact media check to admit CSV),
#: planning050 (the workspace-layout drop) and planning051 (the workspace
#: artifact path addition). Every
#: claim this module makes is about checkpoint/ownership/fence behavior, not
#: about one specific revision, so the fixture lands at the CURRENT head and
#: asserts this constant instead of a stale literal.
INSTALLED_HEAD_REVISION = "planning051"


@pytest.fixture(autouse=True)
def remove_test_triggers(pg_lane):
    lane_url, _ = pg_lane
    with psycopg.connect(lane_url, autocommit=True) as conn:
        if conn.execute("SELECT to_regclass('checkpoints')").fetchone()[0]:
            conn.execute(
                """
                DO $$ DECLARE item record;
                BEGIN
                  FOR item IN SELECT tgname FROM pg_trigger
                    WHERE tgrelid = 'checkpoints'::regclass AND NOT tgisinternal
                  LOOP EXECUTE format('DROP TRIGGER %I ON checkpoints', item.tgname); END LOOP;
                END $$;
                """
            )
        for table in ("checkpoint_writes", "conversation_sessions"):
            if conn.execute("SELECT to_regclass(%s)", (table,)).fetchone()[0]:
                conn.execute(
                    f"SELECT 1 FROM pg_trigger WHERE tgrelid='{table}'::regclass"
                )
        for function in (
            "expire_checkpoint_lease",
            "cancel_checkpoint_run",
            "archive_checkpoint_conversation",
            "fail_session_head",
            "kill_checkpoint_writer",
        ):
            conn.execute(f"DROP FUNCTION IF EXISTS {function}() CASCADE")


@pytest.fixture(scope="module")
def pg_lane(tmp_path_factory):
    """One owned schema inside ``openship_test`` for the checkpoint proofs.

    Observed mismatch (recorded 2026-11-21 and re-recorded 2026-11-24): this
    module used to run ``upgrade head`` while asserting the stamp
    ``planning040``; head has since moved past planning047 (planning046 at
    Task 18, planning047 at Task 19B, planning048 Task 1's additive
    generation marker) to planning049, the planning050 layout drop and the
    planning051 workspace-path addition, the head
    the fixture lands on. The fixture now migrates to the CURRENT head and
    asserts the module's ``INSTALLED_HEAD_REVISION`` constant, keeping the
    head-regression coverage instead of pinning any old revision literal.
    """
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    work = tmp_path_factory.mktemp("guarded-checkpoints")
    with open_pg_scope(os.environ.get("TEST_POSTGRES_URL", ""), workdir=work) as scope:
        engine = scope.engine
        with engine.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar_one()
                == INSTALLED_HEAD_REVISION
            )
        yield scope.database_url, engine


@pytest.fixture
def owner_context(pg_lane):
    lane_url, engine = pg_lane
    suffix = uuid.uuid4().hex
    with Session(engine, expire_on_commit=False) as db:
        user = User(
            username=f"guarded_{suffix}",
            email=f"guarded_{suffix}@example.test",
            password_hash="test-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"guarded {suffix}")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="guarded checkpoint"
        )
        db.add(conversation)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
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
            #: Task 1's 048-era admission surface: guarded writes require state
            #: version 2 (the fence claims below pin owner/fence/lease behavior,
            #: not a schema revision).
            state_version=2,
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
                owner_id="checkpoint-test",
                lease_until=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        db.commit()
    from src.openship.runs.sessions.ownership import SessionOwner

    owner = SessionOwner(session.id, 1, run.id, 1)
    return lane_url, engine, owner, project.id, conversation.id, run.id


@pytest.fixture
def saver(owner_context):
    lane_url, _, owner, *_ = owner_context
    from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver

    conn = psycopg.connect(lane_url, autocommit=True)
    checkpointer = GuardedPostgresSaver(conn, owner=owner)
    checkpointer.setup()
    try:
        yield checkpointer
    finally:
        conn.close()


def _checkpoint(value="one"):
    checkpoint = empty_checkpoint()
    checkpoint.update(
        id=uuid.uuid4().hex,
        channel_values={"state": {"value": value}},
        channel_versions={"state": "1"},
        versions_seen={},
        updated_channels=["state"],
    )
    return checkpoint


def _config(owner, checkpoint_id=None):
    configurable = {"thread_id": str(owner.session_id), "checkpoint_ns": ""}
    if checkpoint_id is not None:
        configurable["checkpoint_id"] = checkpoint_id
    return {"configurable": configurable}


def _counts(conn, session_id):
    return {
        table: conn.execute(
            f"SELECT count(*) FROM {table}"
            + (" WHERE thread_id = %s" if table != "session_checkpoint_receipts" else " WHERE session_id = %s"),
            (str(session_id),),
        ).fetchone()[0]
        for table in TABLES
    }


def test_valid_owner_persists_and_reads_accepted_head(saver, owner_context):
    from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver

    lane_url, _, owner, *_ = owner_context
    checkpoint = _checkpoint()
    saved = saver.put(_config(owner), checkpoint, {}, {"state": "1"})
    assert saved["configurable"]["checkpoint_id"] == checkpoint["id"]
    assert saver.get_tuple(_config(owner)).checkpoint["channel_values"]["state"] == {
        "value": "one"
    }
    with psycopg.connect(lane_url) as conn:
        assert _counts(conn, owner.session_id) == {
            "checkpoints": 1,
            "checkpoint_blobs": 1,
            "checkpoint_writes": 0,
            "session_checkpoint_receipts": 1,
        }
        head_id, receipt_id = conn.execute(
            """
            SELECT s.accepted_head_id, r.id
              FROM conversation_sessions s
              JOIN session_checkpoint_receipts r ON r.session_id=s.id
             WHERE s.id=%s
            """,
            (owner.session_id,),
        ).fetchone()
        assert head_id == receipt_id
    assert isinstance(saver, GuardedPostgresSaver)


def test_worker_context_constructs_autocommit_guarded_saver_and_writes(owner_context):
    from types import SimpleNamespace

    from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver
    from src.openship.runs.worker import Worker

    _lane_url, engine, owner, *_ = owner_context
    worker = Worker.__new__(Worker)
    worker.engine = engine
    worker.checkpointer = object()
    worker._checkpointer_injected = False
    session = SimpleNamespace(id=owner.session_id, epoch=owner.epoch)
    claim = SimpleNamespace(run_id=owner.run_id, fence=owner.fence)

    with worker._v6_saver_context(session, claim) as actual:
        assert isinstance(actual, GuardedPostgresSaver)
        assert actual.conn.autocommit is True
        actual.setup()
        checkpoint = _checkpoint("worker-context")
        actual.put(_config(owner), checkpoint, {}, {"state": "1"})
        assert actual.get_tuple(_config(owner)).checkpoint["channel_values"]["state"] == {
            "value": "worker-context"
        }


def test_put_and_pending_writes_rollback_with_expired_lease(saver, owner_context):
    from src.openship.runs.sessions.checkpointer import OwnershipError

    lane_url, _, owner, *_ = owner_context
    checkpoint = _checkpoint()
    with psycopg.connect(lane_url, autocommit=True) as conn:
        conn.execute(
            "UPDATE run_jobs SET lease_until = clock_timestamp() - interval '1 second' WHERE run_id = %s",
            (owner.run_id,),
        )
        before = _counts(conn, owner.session_id)
        before_head = conn.execute(
            "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id=%s",
            (owner.session_id,),
        ).fetchone()[0]
    with pytest.raises(OwnershipError):
        saver.put(_config(owner), checkpoint, {}, {"state": "1"})
    with pytest.raises(OwnershipError):
        saver.put_writes(_config(owner, checkpoint["id"]), [("state", 1)], "task")
    with psycopg.connect(lane_url) as conn:
        assert _counts(conn, owner.session_id) == before
        assert conn.execute(
            "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id = %s",
            (owner.session_id,),
        ).fetchone()[0] == before_head


def test_expiry_during_write_rolls_back(saver, owner_context):
    from src.openship.runs.sessions.checkpointer import OwnershipError

    lane_url, _, owner, *_ = owner_context
    with psycopg.connect(lane_url, autocommit=True) as conn:
        conn.execute("""
            CREATE FUNCTION expire_checkpoint_lease() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
              UPDATE run_jobs SET lease_until = clock_timestamp() - interval '1 second'
               WHERE run_id = (SELECT owner_run_id FROM conversation_sessions
                                WHERE id = NEW.thread_id::uuid);
              RETURN NEW;
            END $$;
            """)
        conn.execute(
            "CREATE TRIGGER expire_checkpoint_lease BEFORE INSERT ON checkpoints "
            "FOR EACH ROW EXECUTE FUNCTION expire_checkpoint_lease()"
        )
        before = _counts(conn, owner.session_id)
    with pytest.raises(OwnershipError):
        saver.put(_config(owner), _checkpoint(), {}, {"state": "1"})
    with psycopg.connect(lane_url) as conn:
        assert _counts(conn, owner.session_id) == before


def test_stale_owner_rejected_while_successor_writes(saver, owner_context):
    from src.openship.runs.sessions.checkpointer import (
        GuardedPostgresSaver,
        OwnershipError,
    )
    from src.openship.runs.sessions.ownership import SessionOwner

    lane_url, _, owner, *_ = owner_context
    successor_run = uuid.uuid4()
    with psycopg.connect(lane_url, autocommit=True) as conn:
        conn.execute("UPDATE runs SET status='completed' WHERE id=%s", (owner.run_id,))
        conn.execute(
            "INSERT INTO runs (id, conversation_id, project_id, session_id, status, kind, graph_version, fence) "
            "SELECT %s, conversation_id, project_id, id, 'running', 'chat', 6, 2 FROM conversation_sessions WHERE id = %s",
            (successor_run, owner.session_id),
        )
        conn.execute(
            "INSERT INTO run_jobs (id, run_id, fence, owner_id, lease_until) VALUES (%s, %s, 2, 'successor', clock_timestamp() + interval '5 minutes')",
            (uuid.uuid4(), successor_run),
        )
        conn.execute(
            "UPDATE conversation_sessions SET owner_run_id=%s, owner_fence=2 WHERE id=%s",
            (successor_run, owner.session_id),
        )
    stale = GuardedPostgresSaver(psycopg.connect(lane_url, autocommit=True), owner=owner)
    newer = SessionOwner(owner.session_id, owner.epoch, successor_run, 2)
    current = GuardedPostgresSaver(psycopg.connect(lane_url, autocommit=True), owner=newer)
    try:
        with pytest.raises(OwnershipError):
            stale.put(_config(owner), _checkpoint(), {}, {"state": "1"})
        with pytest.raises(OwnershipError):
            stale.put_writes(_config(owner, "nope"), [("state", "stale")], "stale")
        current.put(_config(newer), _checkpoint(), {}, {"state": "1"})
    finally:
        stale.conn.close()
        current.conn.close()


def _test_owner_mutation_rolls_back(saver, owner_context, mutation):
    from src.openship.runs.sessions.checkpointer import OwnershipError

    lane_url, _, owner, _, conversation_id, _ = owner_context
    first = None
    if mutation == "archive":
        first = _checkpoint()
        saver.put(_config(owner), first, {}, {"state": "1"})
    with psycopg.connect(lane_url, autocommit=True) as conn:
        if mutation == "cancel":
            conn.execute("""
                CREATE FUNCTION cancel_checkpoint_run() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN UPDATE runs SET status='cancelled' WHERE id =
                  (SELECT owner_run_id FROM conversation_sessions WHERE id=NEW.thread_id::uuid);
                RETURN NEW; END $$;
                """)
        else:
            conn.execute("""
                CREATE FUNCTION archive_checkpoint_conversation() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN UPDATE conversations SET archived_at=clock_timestamp() WHERE id =
                  (SELECT conversation_id FROM conversation_sessions WHERE id=NEW.thread_id::uuid);
                RETURN NEW; END $$;
                """)
        target_table = "checkpoints" if mutation == "cancel" else "checkpoint_writes"
        conn.execute(
            f"CREATE TRIGGER mutate_owner BEFORE INSERT ON {target_table} "
            f"FOR EACH ROW EXECUTE FUNCTION {'cancel_checkpoint_run' if mutation == 'cancel' else 'archive_checkpoint_conversation'}()"
        )
        before = _counts(conn, owner.session_id)
    with pytest.raises(OwnershipError):
        if mutation == "cancel":
            saver.put(_config(owner), _checkpoint(), {}, {"state": "1"})
        else:
            assert first is not None
            saver.put_writes(_config(owner, first["id"]), [("state", "x")], "task")
    with psycopg.connect(lane_url) as conn:
        assert _counts(conn, owner.session_id) == before
        if mutation == "cancel":
            assert conn.execute(
                "SELECT status FROM runs WHERE id=%s", (owner.run_id,)
            ).fetchone()[0] == "running"
        else:
            assert conn.execute(
                "SELECT archived_at FROM conversations WHERE id=%s",
                (conversation_id,),
            ).fetchone()[0] is None


def test_cancellation_racing_put_rolls_back(saver, owner_context):
    _test_owner_mutation_rolls_back(saver, owner_context, "cancel")


def test_archive_racing_put_writes_rolls_back(saver, owner_context):
    _test_owner_mutation_rolls_back(saver, owner_context, "archive")


def test_takeover_reads_only_accepted_lineage(saver, owner_context):
    lane_url, _, owner, *_ = owner_context
    first = _checkpoint("accepted")
    saver.put(_config(owner), first, {}, {"state": "1"})
    higher = _checkpoint("unaccepted")
    with psycopg.connect(lane_url, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO checkpoints (thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, checkpoint, metadata) "
            "VALUES (%s, '', %s, %s, %s, %s)",
            (
                str(owner.session_id),
                higher["id"],
                first["id"],
                psycopg.types.json.Jsonb(higher),
                psycopg.types.json.Jsonb({}),
            ),
        )
        stale_writes = saver._dump_writes(
            str(owner.session_id),
            "",
            higher["id"],
            "stale-task",
            "",
            [("state", "must-not-resume")],
        )
        conn.cursor().executemany(saver.INSERT_CHECKPOINT_WRITES_SQL, stale_writes)
    assert saver.get_tuple(_config(owner)).checkpoint["id"] == first["id"]
    assert saver.get_tuple(_config(owner, higher["id"])) is None
    assert saver.get_tuple(_config(owner)).pending_writes == []


def test_head_update_failure_rolls_back(saver, owner_context):
    lane_url, _, owner, *_ = owner_context
    with psycopg.connect(lane_url, autocommit=True) as conn:
        conn.execute(
            """
            CREATE FUNCTION fail_session_head() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'injected head failure'; END $$;
            CREATE TRIGGER fail_session_head BEFORE UPDATE ON conversation_sessions
            FOR EACH ROW EXECUTE FUNCTION fail_session_head()
            """
        )
        before = _counts(conn, owner.session_id)
    with pytest.raises(psycopg.Error, match="injected head failure"):
        saver.put(_config(owner), _checkpoint(), {}, {"state": "1"})
    with psycopg.connect(lane_url) as conn:
        assert _counts(conn, owner.session_id) == before


def test_transaction_death_leaves_no_partial_write(saver, owner_context):
    # A trigger terminates this saver connection after the checkpoint INSERT.
    lane_url, _, owner, *_ = owner_context
    conn = saver.conn
    with psycopg.connect(lane_url, autocommit=True) as killer:
        pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
        killer.execute(f"""
            CREATE FUNCTION kill_checkpoint_writer() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN PERFORM pg_terminate_backend({int(pid)}); RETURN NEW; END $$;
            """)
        killer.execute(
            "CREATE TRIGGER kill_checkpoint_writer BEFORE INSERT ON checkpoints "
            "FOR EACH ROW EXECUTE FUNCTION kill_checkpoint_writer()"
        )
    with pytest.raises(psycopg.Error):
        saver.put(_config(owner), _checkpoint(), {}, {"state": "1"})
    with psycopg.connect(lane_url) as check:
        assert _counts(check, owner.session_id) == dict.fromkeys(TABLES, 0)


def test_exact_replay_is_noop_and_conflict_fails(saver, owner_context):
    from src.openship.runs.sessions.checkpointer import OwnershipError

    lane_url, _, owner, *_ = owner_context
    checkpoint = _checkpoint()
    config = _config(owner)
    saved = saver.put(config, checkpoint, {}, {"state": "1"})
    before = None
    with psycopg.connect(lane_url) as conn:
        before = _counts(conn, owner.session_id)
    assert saver.put(config, checkpoint, {}, {"state": "1"}) == saved
    conflicting = {**checkpoint, "channel_values": {"state": {"value": "different"}}}
    with pytest.raises(OwnershipError):
        saver.put(config, conflicting, {}, {"state": "1"})
    saver.put_writes(saved, [("state", "write")], "task")
    with psycopg.connect(lane_url) as conn:
        after_write = _counts(conn, owner.session_id)
    saver.put_writes(saved, [("state", "write")], "task")
    with pytest.raises(OwnershipError):
        saver.put_writes(saved, [("state", "conflict")], "task")
    with pytest.raises(OwnershipError):
        saver.put_writes(_config(owner, "foreign"), [("state", "x")], "task")
    with psycopg.connect(lane_url) as conn:
        assert _counts(conn, owner.session_id) == after_write
        assert before["checkpoints"] == 1


def test_actual_graph_pending_write_ordering(saver, owner_context):
    from langgraph.graph import END, START, StateGraph
    from typing_extensions import TypedDict

    lane_url, _, owner, *_ = owner_context

    class State(TypedDict, total=False):
        left: str
        right: str

    graph = StateGraph(State)
    graph.add_node("left", lambda _: {"left": "L"})
    graph.add_node("right", lambda _: {"right": "R"})
    graph.add_edge(START, "left")
    graph.add_edge(START, "right")
    graph.add_edge("left", END)
    graph.add_edge("right", END)
    compiled = graph.compile(checkpointer=saver)
    config = _config(owner)
    assert compiled.invoke({}, config, durability="sync") == {
        "left": "L",
        "right": "R",
    }
    saved = saver.get_tuple(config)
    assert saved is not None
    with psycopg.connect(lane_url) as conn:
        assert saved.config["configurable"]["checkpoint_id"] == conn.execute(
            "SELECT accepted_checkpoint_id FROM conversation_sessions WHERE id=%s",
            (owner.session_id,),
        ).fetchone()[0]
    assert compiled.invoke({}, config, durability="sync") == {
        "left": "L",
        "right": "R",
    }
    with psycopg.connect(lane_url) as conn:
        writes = conn.execute(
            "SELECT channel, task_path FROM checkpoint_writes WHERE thread_id=%s",
            (str(owner.session_id),),
        ).fetchall()
        assert len(writes) >= 2
        assert {row[0] for row in writes} >= {"left", "right"}


def test_other_session_progresses_during_external_io(owner_context):
    from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver
    from src.openship.runs.sessions.ownership import SessionOwner

    lane_url, engine, owner_a, *_ = owner_context
    # A's node is blocked outside the saver transaction; B owns an independently
    # seeded session and must be able to commit while that I/O is in progress.
    from langgraph.graph import END, START, StateGraph

    started, release = Event(), Event()
    graph = StateGraph(dict)

    def external(_):
        started.set()
        assert release.wait(10)
        return {"done": True}

    graph.add_node("external", external)
    graph.add_edge(START, "external")
    graph.add_edge("external", END)
    with Session(engine, expire_on_commit=False) as db:
        suffix = uuid.uuid4().hex
        user = User(
            username=f"external_{suffix}",
            email=f"external_{suffix}@example.test",
            password_hash="test-hash",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"external {suffix}")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="external checkpoint"
        )
        db.add(conversation)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            status="running",
            kind="chat",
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
            #: Task 1's 048-era admission surface: guarded writes require state
            #: version 2 (the fence claims below pin owner/fence/lease behavior,
            #: not a schema revision).
            state_version=2,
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
                owner_id="external-worker",
                lease_until=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        db.commit()
    owner_b = SessionOwner(session.id, 1, run.id, 1)
    conn_a = psycopg.connect(lane_url, autocommit=True)
    saver_a = GuardedPostgresSaver(conn_a, owner=owner_a)
    worker = Thread(target=lambda: graph.compile(checkpointer=saver_a).invoke({}, _config(owner_a)))
    worker.start()
    assert started.wait(10)
    conn_b = psycopg.connect(lane_url, autocommit=True)
    saver_b = GuardedPostgresSaver(conn_b, owner=owner_b)
    checkpoint_b = _checkpoint("other-session")
    saver_b.put(_config(owner_b), checkpoint_b, {}, {"state": "1"})
    conn_b.close()
    release.set()
    worker.join(10)
    assert not worker.is_alive()
    conn_a.close()


def test_readiness_fails_without_tables(pg_lane):
    from src.openship.runs.checkpoints import get_checkpointer

    lane_url, _ = pg_lane
    schema = f"empty_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(lane_url, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    empty_schema_url = scoped_search_path(lane_url, schema)
    try:
        with pytest.raises(RuntimeError, match="required tables"), get_checkpointer(
            empty_schema_url, require_tables=True
        ):
            pass
    finally:
        with psycopg.connect(lane_url, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
