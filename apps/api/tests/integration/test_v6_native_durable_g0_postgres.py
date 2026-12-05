"""The connected G0 journey over the PRODUCTION guarded durable saver (Task 1).

The credential-free half of G0 (:mod:`tests.test_v6_native_connected`) stands
the saver down at the worker's declared injection edge - a disclosed in-memory
stand-in. This module closes the other half on the user-authorized PostgreSQL
lane: the SAME connected journey (auth, the server's conversation-creation door,
real inbox admission, the maintained queue claim, ``Worker.process_job`` and the
maintained relay) runs with NO saver injected at all, so the production worker
builds its own :class:`GuardedPostgresSaver` on its own connection to the ONE
owned schema - application database, checkpoint tables and guard transactions
all live in the same ``planning_v2_test_<32 hex>`` schema.

What the case proves, from the durable rows the guarded saver itself wrote:

* both turns are recorded as PER-INVOCATION guarded calls (one entry per
  ``put``/``put_writes``/``get_tuple`` of the real saver, with the thread and
  checkpoint target each call carried) on the SAME root thread
  ``str(session_id)`` - never the deduplicated thread list the credential-free
  stand-in feeds;
* the checkpoint bytes really persisted (``checkpoints`` / ``checkpoint_blobs``
  rows and channel digests read back between the turns) and the SECOND turn
  read them - its ``get_tuple`` returned turn one's accepted checkpoint id, its
  new checkpoints parent onto rows that are present in the schema, at least one
  of them a row turn one persisted, and its model requests carry the first
  public answer;
* the owner/fence guard is EXERCISED: a forged fence refuses the guarded write
  with its own ownership error and ZERO checkpoint write (G0 scope only - no
  G3 replay qualification here);
* zero nested task-graph constructions, zero live provider factory calls and
  zero seeded task/plan/attempt/operation/verdict rows.
"""

from __future__ import annotations

import hashlib
import os
import uuid

import psycopg
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import text as sa_text

from src.openship.chat.models import Conversation
from src.openship.config import settings
from src.openship.runs.sessions.checkpointer import (
    GuardedPostgresSaver,
    OwnershipError,
)
from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.sessions.ownership import SessionOwner
from src.openship.runs.task_graph import build_task_graph
from src.openship.workspace.models import Project
from tests.fixtures.planning_v2.native_journey import NativeJourney
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    open_pg_scope,
    require_lane,
)

#: The first scripted answer the maintained scenario script publishes; the
#: second turn must carry it, which is what the continuity claim reads.
_FIRST_ANSWER = "first public answer"



pytestmark = [pytest.mark.postgres, pytest.mark.owned_planning_v2_scope]


@pytest.fixture
def guarded_lane(monkeypatch, client, tmp_path):
    """One owned schema holding the application AND the guarded saver."""
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    with open_pg_scope(os.environ.get("TEST_POSTGRES_URL", ""), workdir=tmp_path) as scope:
        monkeypatch.setattr(settings, "database_url", scope.sql_url)
        #: The application's doors resolve their session factory at call time,
        #: so the whole journey - auth, creation, admission, snapshot - lands
        #: in the one owned schema. Nothing is shared with the SQLite lane and
        #: nothing is shared with the manual-QA ``openship`` database.
        monkeypatch.setattr("src.openship.database.session.SessionLocal", scope.sessions)
        monkeypatch.setattr("src.openship.runs.routes.SessionLocal", scope.sessions)
        monkeypatch.setattr("src.openship.events.fanout.SessionLocal", scope.sessions)
        yield scope


def _guarded_writes(scope) -> dict:
    """The durable rows the guarded saver wrote, read back from the owned schema.

    Every entry is a row the production :class:`GuardedPostgresSaver` wrote:
    receipts only it can author, ``checkpoints``/``checkpoint_blobs``/
    ``checkpoint_writes`` rows the maintained saver wrote inside its guarded
    transactions, and the session's accepted head it updated. Channel bytes are
    reduced to digests so the claim compares persisted bytes, not identity.
    """
    with scope.engine.connect() as connection:
        checkpoints = connection.execute(
            sa_text(
                "SELECT thread_id, checkpoint_ns, checkpoint_id,"
                " parent_checkpoint_id, type FROM checkpoints"
            )
        ).fetchall()
        blobs = connection.execute(
            sa_text(
                "SELECT thread_id, checkpoint_ns, channel, version, type, blob"
                " FROM checkpoint_blobs"
            )
        ).fetchall()
        writes = connection.execute(
            sa_text(
                "SELECT thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel"
                " FROM checkpoint_writes"
            )
        ).fetchall()
        receipts = connection.execute(
            sa_text(
                "SELECT session_id, parent_checkpoint_id, checkpoint_id,"
                " write_digest, checkpoint_digest FROM session_checkpoint_receipts"
            )
        ).fetchall()
        heads = connection.execute(
            sa_text(
                "SELECT id, epoch, owner_run_id, owner_fence, state_version,"
                " graph_version, status, accepted_checkpoint_id,"
                " accepted_checkpoint_digest FROM conversation_sessions"
            )
        ).fetchall()
    return {
        "threads": {str(row[0]) for row in checkpoints} | {str(row[0]) for row in writes},
        "checkpoint_ids": {str(row[2]) for row in checkpoints},
        "roots": sorted(
            (str(row[0]), row[1], str(row[2]), str(row[3])) for row in checkpoints
        ),
        "blob_digests": sorted(
            (
                str(row[0]),
                row[1],
                row[2],
                row[3],
                row[4],
                hashlib.sha256(bytes(row[5]) if row[5] is not None else b"").hexdigest(),
            )
            for row in blobs
        ),
        "write_ids": {str(row[2]) for row in writes},
        "receipts": sorted(tuple(str(value) for value in row) for row in receipts),
        "heads": sorted(tuple(str(value) for value in row) for row in heads),
    }


def _thread_of(config) -> str:
    """The checkpoint thread one guarded saver call was made for."""
    configurable = (config or {}).get("configurable") or {}
    return str(configurable.get("thread_id"))


def _checkpoint_target(config) -> str:
    """The checkpoint id one guarded saver call carried with it."""
    configurable = (config or {}).get("configurable") or {}
    return str(configurable.get("checkpoint_id"))


def test_guarded_postgres_saver_drives_the_native_g0_journey(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """Two turns, one root thread, guarded writes the next turn reads back."""
    scope = guarded_lane
    #: The journey authenticates through the maintained registration door
    #: (``tests/conftest.py``'s auth fixtures), which now lands in the owned
    #: schema; the companion seeds no user, project or conversation row of its
    #: own, so the schema holds exactly the one active project that door made.
    with scope.sessions() as db:
        assert (
            db.query(Project).filter(Project.archived_at.is_(None)).count()
            == 1
        ), "the registration door's own default project is the only active project"

    nested_graphs: list[str] = []
    maintained_build = build_task_graph

    def counting_build_task_graph(*args, **kwargs):
        nested_graphs.append("nested")
        return maintained_build(*args, **kwargs)

    monkeypatch.setattr(
        "src.openship.runs.task_graph.build_task_graph", counting_build_task_graph
    )
    built_in_memory: list[str] = []
    maintained_memory_saver = InMemorySaver

    def counting_memory_saver(*args, **kwargs):
        built_in_memory.append("in-memory")
        return maintained_memory_saver(*args, **kwargs)

    monkeypatch.setattr("langgraph.checkpoint.memory.InMemorySaver", counting_memory_saver)

    #: PER-INVOCATION receipts of the REAL guarded saver's own calls: one entry
    #: per ``put``/``put_writes``/``get_tuple`` of the production class, with
    #: the thread and checkpoint target each call carried and the checkpoint id
    #: each read returned. This wraps the maintained methods; it injects no
    #: saver into the worker and replaces no saver behavior. The credential-free
    #: lane's deduplicated thread list records no such per-call facts.
    observations: list[tuple[str, str, str]] = []
    #: In-situ probe state: armed once turn one has landed, fired on the first
    #: guarded pending write of turn two.
    probe: dict = {"armed": False, "done": False}
    maintained_put = GuardedPostgresSaver.put
    maintained_put_writes = GuardedPostgresSaver.put_writes
    maintained_get_tuple = GuardedPostgresSaver.get_tuple

    def recording_put(self, config, *args, **kwargs):
        observations.append(("put", _thread_of(config), _checkpoint_target(config)))
        return maintained_put(self, config, *args, **kwargs)

    def recording_put_writes(self, config, *args, **kwargs):
        observations.append(("put_writes", _thread_of(config), _checkpoint_target(config)))
        if probe["armed"] and not probe["done"]:
            #: The fence is exercised IN SITU on the live saver, mid-journey,
            #: against a target this saver never put: the pending-write rule
            #: must refuse it and contribute nothing to the schema.
            probe["done"] = True
            probe["refusal"] = None
            probe["target"] = str(uuid.uuid4())
            try:
                maintained_put_writes(
                    self,
                    {
                        "configurable": {
                            "thread_id": _thread_of(config),
                            "checkpoint_ns": "",
                            "checkpoint_id": probe["target"],
                        }
                    },
                    [("probe", "forged-target")],
                    "probe-task",
                )
                probe["refusal"] = "accepted"
            except OwnershipError as refused:
                probe["refusal"] = str(refused)
        return maintained_put_writes(self, config, *args, **kwargs)

    def recording_get_tuple(self, config, *args, **kwargs):
        result = maintained_get_tuple(self, config, *args, **kwargs)
        observations.append(
            (
                "get_tuple",
                _thread_of(config),
                str(result.checkpoint["id"]) if result is not None else "none",
            )
        )
        return result

    monkeypatch.setattr(GuardedPostgresSaver, "put", recording_put)
    monkeypatch.setattr(GuardedPostgresSaver, "put_writes", recording_put_writes)
    monkeypatch.setattr(GuardedPostgresSaver, "get_tuple", recording_get_tuple)

    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        session_factory=scope.sessions,
        #: No saver injected: the production worker builds the guarded saver.
        checkpointer=None,
    )
    conversation_id = journey.create_conversation(title="Guarded durable G0")
    assert journey.saver is None, "the companion injects no saver anywhere"

    assert journey.submit("first turn")["status_code"] == 202
    assert journey.drain() == [True]
    after_first = _guarded_writes(scope)
    first_observations = list(observations)
    #: Arm the in-situ probe: the next guarded pending write of the SECOND turn
    #: carries a forged target on the live saver.
    probe["armed"] = True

    assert journey.submit("second turn")["status_code"] == 202
    assert journey.drain() == [True]
    after_second = _guarded_writes(scope)
    second_observations = list(observations)

    from src.openship.runs.models import Run

    with scope.sessions() as db:
        sessions = db.query(ConversationSession).filter_by(
            conversation_id=uuid.UUID(conversation_id)
        ).all()
        labeled = db.get(Conversation, uuid.UUID(conversation_id))
        last_run = (
            db.query(Run)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(Run.created_at.desc())
            .first()
        )
    assert len(sessions) == 1, "one session owns the whole journey"
    assert labeled.agent_runtime == RUNTIME_GENERATION, (
        "the server's creation door labeled the conversation this runtime's"
    )
    session_row = sessions[0]
    assert session_row.graph_version == 6 and session_row.state_version == 2
    assert (
        session_row.status,
        session_row.owner_run_id,
        session_row.owner_fence,
    ) == ("idle", None, None)
    assert last_run is not None

    # Per-invocation guarded calls, both turns on the same root thread.
    root_thread = str(session_row.id)
    assert first_observations and len(second_observations) > len(first_observations) > 0, (
        "per-invocation evidence: turn one made guarded saver calls of its own"
        " and turn two made more of its own after it"
    )
    assert {_thread for _method, _thread, _detail in second_observations} == {root_thread}, (
        "every guarded saver call - write and read - was made for the ONE root"
        " session thread; the journey fabricated no nested thread"
    )
    assert any(method == "put" for method, _thread, _detail in first_observations), (
        "turn one really wrote through the guarded saver's put"
    )
    turn_two_calls = second_observations[len(first_observations) :]
    assert any(method == "put" for method, _thread, _detail in turn_two_calls), (
        "turn two wrote guarded writes of its own, not just turn one's"
    )
    assert any(method == "get_tuple" for method, _thread, _detail in turn_two_calls), (
        "turn two started by reading the guarded saver, on the same thread"
    )
    assert all(
        detail in after_second["checkpoint_ids"] or detail == "None"
        for _method, _thread, detail in turn_two_calls
    ), (
        "every checkpoint id a guarded call carried is a row the schema holds"
        " - the per-invocation receipts and the durable rows agree"
    )

    # The receipts only the guarded saver can author, and the head it moved.
    assert after_first["receipts"] and len(after_second["receipts"]) > len(
        after_first["receipts"]
    ) > 0, (
        "the guarded saver authored receipts for both turns, and turn two's"
        " turn wrote receipts of its own on the same session"
    )
    assert after_first["threads"] == after_second["threads"] == {root_thread}, (
        "every checkpoint row this journey wrote lives on the ONE root session"
        " thread"
    )
    first_head = _accepted_head(after_first)
    second_head = _accepted_head(after_second)
    assert first_head is not None and second_head is not None
    assert first_head != second_head, "the accepted head moved between the turns"
    assert _stable_session_fields(after_first) == _stable_session_fields(after_second), (
        "the session's identity, epoch, status and versions stayed put for put;"
        " only the accepted-head fields moved between the turns"
    )

    # The bytes persisted, and the second turn read them back.
    assert after_first["blob_digests"] and after_second["blob_digests"], (
        "channel-value bytes really persisted in the owned schema"
    )
    first_digests = set(after_first["blob_digests"])
    second_digests = set(after_second["blob_digests"])
    assert first_digests < second_digests, (
        "turn one's persisted bytes stay in the schema while turn two adds its"
        " own - a real before/after digest comparison"
    )
    assert after_first["checkpoint_ids"] < after_second["checkpoint_ids"], (
        "turn one's checkpoint rows are still present when turn two's were"
        " written alongside them"
    )
    new_roots = [
        row for row in after_second["roots"] if row[2] not in after_first["checkpoint_ids"]
    ]
    assert new_roots, "turn two wrote new checkpoints on the root thread"
    assert all(
        row[3] in after_second["checkpoint_ids"] or row[3] == "None" for row in new_roots
    ), "every new checkpoint's parent row is present in the owned schema"
    crossing = [row for row in new_roots if row[3] in after_first["checkpoint_ids"]]
    assert crossing, (
        "turn two's chain continues from a row turn one persisted: the durable"
        " chain crosses the turn boundary inside one thread"
    )
    reads_after_first = [
        detail for method, _thread, detail in turn_two_calls if method == "get_tuple"
    ]
    assert reads_after_first and all(
        read in after_first["checkpoint_ids"] for read in reads_after_first
    ), (
        "the guarded reads made after turn one returned exactly the checkpoint"
        " ids turn one persisted - turn two read turn one's bytes back"
    )

    # The fence is also exercised IN SITU: the live saver, mid-second-turn, was
    # asked for a pending write against a target it never put.
    assert probe["done"] and probe["refusal"] != "accepted", (
        "the live guarded saver refused a pending write for a target it never"
        " put - the in-flight tolerance names only the saver's own child"
    )
    assert "pending writes target is not the accepted checkpoint" in probe["refusal"], (
        "the refusal names the pending-write fence, not some other failure"
    )
    assert probe["target"] not in after_second["checkpoint_ids"] | after_second["write_ids"], (
        "the refused forged target authored no checkpoint row and no pending"
        " write row for the rest of the journey"
    )

    # Continuity through the model door: the second turn carried the answer.
    assert journey.requests == 4 and journey.script_consumed == 4
    second_interpretation = journey.transport.observed_requests[2]
    second_answer = journey.transport.observed_requests[3]
    assert any(_FIRST_ANSWER in content for content in second_interpretation)
    assert any(_FIRST_ANSWER in content for content in second_answer)

    # Zero seeded work: informational turns mint nothing on the task side.
    ledger = journey.ledger()
    assert (
        ledger["tasks"]
        == ledger["plans"]
        == ledger["cycles"]
        == ledger["step_attempts"]
        == ledger["input_bindings"]
        == ledger["decisions"]
        == ledger["grants"]
        == ledger["operations"]
        == ledger["tool_attempts"]
        == 0
    ), "informational turns created no task, plan, attempt, operation or verdict row"
    assert nested_graphs == [], "the graph built no nested task graph"
    assert built_in_memory == [], "no in-memory saver was built on this lane"
    assert journey.live_factory_calls == []

    # The owner/fence guard is EXERCISED: a forged fence refuses with zero write.
    forged = SessionOwner(
        session_row.id,
        session_row.epoch,
        last_run.id,
        last_run.fence + 1,
    )
    with psycopg.connect(scope.database_url, autocommit=True) as connection:
        guarded = GuardedPostgresSaver(connection, owner=forged)
        with pytest.raises(OwnershipError) as refused:
            guarded.put(
                {"configurable": {"thread_id": root_thread, "checkpoint_ns": ""}},
                {
                    "id": str(uuid.uuid4()),
                    "ts": "2026-11-24T00:00:00+00:00",
                    "v": 2,
                    "channel_values": {},
                    "channel_versions": {},
                    "versions_seen": {},
                    "updated_channels": [],
                },
                {"source": "forged-fence"},
                {},
            )
        assert "session ownership or eligibility changed" in str(
            refused.value
        ), "the guard refused with its own ownership reason"
    assert _guarded_writes(scope) == after_second, (
        "the refused guarded operation wrote nothing: no receipt, checkpoint,"
        " blob, write row or accepted head moved"
    )


def _accepted_head(view: dict) -> str | None:
    """The session's accepted checkpoint id, as the guarded saver recorded it."""
    heads = [row for row in view["heads"] if row[0]]
    return heads[0][7] if heads else None


def _stable_session_fields(view: dict) -> list[tuple[str, ...]]:
    """Session fields the guarded writes must never move."""
    return [(row[0], row[1], row[4], row[5], row[6]) for row in view["heads"]]
