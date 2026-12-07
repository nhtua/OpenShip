"""The Task 6 continuation legs over the PRODUCTION guarded durable saver.

The credential-free halves (:mod:`tests.test_v6_native_waits` and
:mod:`tests.test_v6_native_continuation`) stand the saver down at the worker's
declared injection edge - a disclosed in-memory stand-in. This module closes the
other half on the user-authorized PostgreSQL lane: the SAME connected journey
(auth, the server's conversation-creation door, real inbox admission, the
maintained queue claim, ``Worker.process_job`` and the maintained relay) runs
with NO saver injected, so the production worker builds its own
:class:`GuardedPostgresSaver` on its own connection to the ONE owned
``planning_v2_test_<32 hex>`` schema - application database, checkpoint tables
and guard transactions all live in that one schema.

What the legs prove, from the durable rows the guarded saver itself wrote:

* interrupt -> resume -> successor: the Copilot plan gate parks a durable wait
  whose OPEN request row the exact-digest decision command resumes; an altered
  digest is refused before any dispatch and writes NOTHING, the approval alone
  moves NEITHER head pointer (the delivery hook defers a recorded successor to
  its own reconciler) and the successor it admitted starts by reading the
  guarded saver - its ``get_tuple`` returned the checkpoint the PARKED turn
  persisted - and extends the chain with new checkpoints whose parent is that
  row, every receipt the resume leg adds naming a real saver row, all on the
  ONE root session thread;
* a claimed command whose child died is replayed exactly once: the abandoned
  lease still names the dead child as the job's owner and contributed NO
  guarded row (the ``put`` transaction never opened), the replacement writer
  settles the SAME claim under its holder identity, and exactly one successor
  run, one grant and one verified END land for it;
* a frozen clock advanced past the request's own recorded expiry refuses the
  command with ``request_expired`` and leaves the wait OPEN with zero durable
  movement, while the person's stop settles that SAME wait to END: the
  deterministic ``task-wait-to-end:{task}`` receipt moves the head while
  ``accepted_checkpoint_id`` stays the last REAL checkpoint row the guarded
  saver persisted - the D10 invariant, never a synthetic cursor id;

plus the pinned allowance snapshot Task 6's helper answers still validates
against HEAD's :class:`ExecutionConfigV6` contract, and the zero-seeded-row
floor: no task, plan, attempt, operation, grant or decision row exists before
the journey's own doors mint it.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text as sa_text

from src.openship.artifacts.models import Artifact
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Run, RunJob
from src.openship.runs.sessions.checkpointer import GuardedPostgresSaver
from src.openship.runs.sessions.eligibility import RUNTIME_GENERATION
from src.openship.runs.sessions.models import (
    ConversationSession,
    SessionCheckpointReceipt,
)
from src.openship.runs.sessions.ownership import SessionOwner
from src.openship.runs.tasks.continuation import reconcile_wait_to_end
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_contracts import (
    ExecutionConfigV6,
    TaskDecisionCommandV2,
)
from src.openship.runs.tasks.v6_decisions import (
    TaskDecisionError,
    apply_task_decision_v2,
)
from src.openship.workspace.models import Project
from tests.fixtures.planning_v2.native_journey import NativeJourney
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    open_pg_scope,
    require_lane,
)
from tests.integration.test_task_allowances_postgres import _pinned_v6_configuration
from tests.test_v6_native_waits import WAGES_CSV, _confirm_payload, _open_request

#: The mean the reviewed wages CSV carries; the successor's published result.json
#: must name it, which is what the successor's continuity claim reads back.
_EXPECTED_MEAN = 35.0

pytestmark = [pytest.mark.postgres, pytest.mark.owned_planning_v2_scope]


@pytest.fixture
def guarded_lane(monkeypatch, client, tmp_path):
    """One owned schema holding the application AND the guarded saver."""
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    with open_pg_scope(os.environ.get("TEST_POSTGRES_URL", ""), workdir=tmp_path) as scope:
        monkeypatch.setattr(settings, "database_url", scope.sql_url)
        #: The application's doors resolve their session factory at call time,
        #: so the whole journey - auth, creation, admission, ledger, snapshot -
        #: lands in the one owned schema.
        monkeypatch.setattr("src.openship.database.session.SessionLocal", scope.sessions)
        monkeypatch.setattr("src.openship.runs.routes.SessionLocal", scope.sessions)
        monkeypatch.setattr("src.openship.events.fanout.SessionLocal", scope.sessions)
        yield scope


def _journey(scope, monkeypatch, client, authorized_client, tmp_path, *, title: str):
    """The maintained connected journey over the owned schema: NO saver injected."""
    import sys

    rayloc_dir = tmp_path / "rayloc-bin"
    rayloc_dir.mkdir(parents=True, exist_ok=True)
    rayloc_bin = rayloc_dir / "rayloc"
    rayloc_bin.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
        encoding="utf-8",
    )
    rayloc_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{rayloc_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="native-wages",
        tools=True,
        session_factory=scope.sessions,
        #: No saver injected: the production worker builds the guarded saver.
        checkpointer=None,
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title=title)
    journey.upload_csv("wages.csv", WAGES_CSV)
    journey.set_agent_mode("copilot")
    return journey, conversation_id


def _thread_of(config) -> str:
    configurable = (config or {}).get("configurable") or {}
    return str(configurable.get("thread_id"))


def _checkpoint_target(config) -> str:
    configurable = (config or {}).get("configurable") or {}
    return str(configurable.get("checkpoint_id"))


def _guarded_view(scope, conversation_id) -> dict:
    """The durable rows the guarded saver wrote for this journey's own session.

    Receipts only :class:`GuardedPostgresSaver` can author, the ``checkpoints``
    / ``checkpoint_blobs`` / ``checkpoint_writes`` rows the maintained saver
    wrote inside its guarded transactions, and the session head it moved.
    Channel bytes are reduced to digests so a claim compares persisted bytes.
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
                "SELECT id, conversation_id, epoch, status, accepted_head_id,"
                " accepted_checkpoint_id, accepted_checkpoint_digest"
                " FROM conversation_sessions"
            )
        ).fetchall()
    cid = str(uuid.UUID(conversation_id))
    own = [row for row in heads if str(row[1]) == cid]
    assert len(own) == 1, "one session owns the whole journey"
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
        "session": tuple(str(value) for value in own[0]),
    }


def _head(view: dict) -> tuple[str, str]:
    """The session's ``(accepted_checkpoint_id, accepted_head_id)`` pair."""
    return view["session"][5], view["session"][4]


def _synthetic_head_id(checkpoint_id: str) -> bool:
    """The durable wait-cursor ids the reconcilers mint, never a saver row."""
    return checkpoint_id.startswith(("task-resume:", "task-wait-to-end:"))


def _recording_saver(monkeypatch, observations: list[tuple[str, str, str]]) -> None:
    """PER-INVOCATION receipts of the REAL guarded saver's own calls.

    One entry per ``put``/``put_writes``/``get_tuple`` of the production class,
    carrying the thread, the checkpoint target and the id a read returned. This
    wraps the maintained methods: it injects no saver into the worker and
    replaces no saver behavior.
    """
    maintained_put = GuardedPostgresSaver.put
    maintained_put_writes = GuardedPostgresSaver.put_writes
    maintained_get_tuple = GuardedPostgresSaver.get_tuple

    def recording_put(self, config, *args, **kwargs):
        observations.append(("put", _thread_of(config), _checkpoint_target(config)))
        return maintained_put(self, config, *args, **kwargs)

    def recording_put_writes(self, config, *args, **kwargs):
        observations.append(("put_writes", _thread_of(config), _checkpoint_target(config)))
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


def _park_the_copilot_plan_gate(scope, journey, conversation_id) -> tuple[TaskRecord, Run]:
    """Run the journey up to the durable wait: the gate parks, nothing dispatches."""
    assert (
        journey.submit("Compute the mean wage and write result.json under key mean")[
            "status_code"
        ]
        == 202
    )
    assert journey.drain() == [True], "the worker parked the wait and processed the command"
    with scope.sessions() as db:
        task = db.query(TaskRecord).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        origin = db.get(Run, task.run_id)
        assert origin.status == "waiting_plan", "the gate parked no plan wait"
        assert db.get(ConversationSession, origin.session_id).status == "waiting"
        assert task.status == "waiting"
        assert db.query(TaskPlanRecord).filter_by(task_id=task.id).count() == 1
        assert db.query(TaskStepAttempt).filter_by(task_id=task.id).count() == 0
        assert (
            db.query(ToolOperation).filter_by(conversation_id=uuid.UUID(conversation_id)).count()
            == 0
        )
    return task, origin


def _stop_command(db, task, session, request, *, action: str) -> TaskDecisionCommandV2:
    """The command the surface displays for the task's own open request."""
    return TaskDecisionCommandV2(
        schema_version=2,
        client_request_id=uuid.uuid4(),
        request_id=request.request_id,
        session_id=session.id,
        epoch=int(session.epoch),
        task_id=task.id,
        originating_run_id=request.run_id,
        plan_revision=int(task.current_revision),
        expected_digest=request.expected_digest,
        allowance_revision=1,
        action=action,
    )


def test_native_interrupt_resume_successor_lands_on_real_pg_checkpoints(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """interrupt -> resume -> successor on ONE thread, with the read-back proof."""
    scope = guarded_lane
    with scope.sessions() as db:
        assert db.query(Project).filter(Project.archived_at.is_(None)).count() == 1, (
            "the registration door's own default project is the only active project"
        )
        assert (
            db.query(TaskRecord).count()
            == db.query(TaskPlanRecord).count()
            == db.query(TaskDecisionRecord).count()
            == 0
        ), "the fixture seeded no task, plan or decision row"

    observations: list[tuple[str, str, str]] = []
    _recording_saver(monkeypatch, observations)
    journey, conversation_id = _journey(
        scope, monkeypatch, client, authorized_client, tmp_path, title="Native continuation"
    )
    assert journey.saver is None, "the companion injects no saver anywhere"

    task, origin = _park_the_copilot_plan_gate(scope, journey, conversation_id)
    parked = _guarded_view(scope, conversation_id)
    parked_checkpoint_ids = set(parked["checkpoint_ids"])
    parked_head = _head(parked)
    assert parked["receipts"] and parked_checkpoint_ids, (
        "the parked turn really wrote guarded rows of its own"
    )
    assert parked_head[0] in parked_checkpoint_ids, (
        "the session's accepted checkpoint is a row the guarded saver persisted"
    )
    assert not _synthetic_head_id(parked_head[0]), "the parked head names a real saver row"
    root_thread = str(origin.session_id)
    assert parked["threads"] == {root_thread}, "every guarded row lives on the root thread"

    with scope.sessions() as db:
        request = _open_request(db, task.id)
        assert request.kind == "plan_confirmation", "the gate opened no plan wait"
        session = db.get(ConversationSession, origin.session_id)
        payload = _confirm_payload(db, task, session, request)
        reviewed_digest = request.expected_digest

    # An altered digest refuses BEFORE any dispatch and writes nothing at all.
    altered = {**payload, "expected_digest": "%064x" % (int(reviewed_digest, 16) ^ 1)}
    refused = client.post(
        f"/api/tasks/{task.id}/decisions", json=altered, headers=authorized_client
    )
    assert refused.status_code != 200, "an altered digest was accepted at the decision door"
    assert refused.json()["error"]["code"], "the refusal names no reason"
    assert journey.drain() == [], "the refused command queued nothing to process"
    assert _guarded_view(scope, conversation_id) == parked, (
        "the refused command wrote no receipt, checkpoint, blob or write row"
    )
    with scope.sessions() as db:
        assert _open_request(db, task.id).expected_digest == reviewed_digest

    # The exact reviewed digest resumes the interrupted node and dispatches the
    # successor the durable ledger records.
    response = client.post(
        f"/api/tasks/{task.id}/decisions", json=payload, headers=authorized_client
    )
    assert response.status_code == 200, response.text
    successor_run_id = uuid.UUID(response.json()["resuming_run_id"])
    assert successor_run_id is not None, "the approval authorized no successor"
    approved = _guarded_view(scope, conversation_id)
    assert approved["receipts"] == parked["receipts"], (
        "the decision door authored no guarded receipt of its own: the reconciler at the"
        " successor's own start does"
    )
    assert approved["checkpoint_ids"] == parked["checkpoint_ids"], (
        "the approval alone persisted no checkpoint of its own"
    )
    assert _head(approved) == parked_head, "the approval alone moved neither head pointer"

    calls_after_approval = len(observations)
    assert journey.drain() == [True], "the successor command was claimed but never processed"
    settled = _guarded_view(scope, conversation_id)
    resume_receipts = [row for row in settled["receipts"] if row not in set(parked["receipts"])]
    assert resume_receipts, "the successor's turn authored no guarded receipt of its own"
    assert all(not _synthetic_head_id(row[2]) for row in resume_receipts), (
        "every receipt the resume leg added names a real checkpoint row the guarded saver"
        " persisted: the durable wait-cursor ids never appear on the resume path"
    )
    successor_calls = observations[calls_after_approval:]
    assert {_thread for _method, _thread, _detail in successor_calls} == {root_thread}, (
        "the successor's guarded calls were all made for the ONE root thread"
    )
    reads = [read for _method, _thread, read in successor_calls if _method == "get_tuple"]
    assert reads and all(read in parked_checkpoint_ids for read in reads), (
        "the successor started by reading back exactly the checkpoint the parked turn"
        " persisted"
    )
    assert any(method == "put" for method, _thread, _detail in successor_calls), (
        "the successor wrote guarded writes of its own, not just the parked turn's"
    )
    new_roots = [row for row in settled["roots"] if row[2] not in parked_checkpoint_ids]
    assert new_roots, "the successor wrote new checkpoints on the root thread"
    assert all(row[3] in settled["checkpoint_ids"] or row[3] == "None" for row in new_roots), (
        "every new checkpoint's parent row is present in the owned schema"
    )
    crossing = [row for row in new_roots if row[3] in parked_checkpoint_ids]
    assert crossing, "the successor's chain continues from a row the parked turn persisted"
    assert set(parked["blob_digests"]) < set(settled["blob_digests"]), (
        "the parked turn's persisted bytes stay while the successor adds its own"
    )
    settled_head = _head(settled)
    assert settled_head[0] in settled["checkpoint_ids"], "the new head is a persisted row"
    assert not _synthetic_head_id(settled_head[0]), (
        "the accepted checkpoint stays a real guarded row: the D10 invariant"
    )
    assert settled_head[0] != parked_head[0], "the accepted head moved across the resume"

    # The successor ran the reviewed document to its own verified END.
    ledger = journey.ledger()
    assert (
        ledger["tasks"] == ledger["plans"] == ledger["decisions"] == 1
    ), "the wait consumed its one request and minted no second task or plan"
    assert ledger["step_attempts"] == 1 and ledger["operations"] == 1
    with scope.sessions() as db:
        task_after = db.get(TaskRecord, task.id)
        attempt = db.query(TaskStepAttempt).filter_by(task_id=task.id).one()
        operation = db.query(ToolOperation).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        uploaded = db.get(Artifact, uuid.UUID(journey.uploaded_ids[0]))
        published = (
            db.query(Artifact)
            .filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "result.json",
            )
            .one()
        )
        session_after = db.get(ConversationSession, origin.session_id)
    assert task_after.status == "completed", "the repaired task did not reach its own END"
    assert json.loads(task_after.verified_steps_json) == ["compute"]
    assert attempt.step_id == "compute" and attempt.status == "succeeded"
    assert str(attempt.run_id) == str(successor_run_id), "the END belongs to the successor"
    assert operation.status == "succeeded"
    stored_csv = (journey.store.root / uploaded.relative_storage_key).read_bytes().decode()
    wage_column = stored_csv.splitlines()[0].split(",").index("wage")
    wages = [int(line.split(",")[wage_column]) for line in stored_csv.splitlines()[1:] if line]
    assert sum(wages) / len(wages) == _EXPECTED_MEAN, (
        "the stored CSV's own mean is the value the published result must name"
    )
    assert json.loads((journey.store.root / published.relative_storage_key).read_bytes()) == {
        "mean": _EXPECTED_MEAN
    }, "the successor's published result.json carries the stored CSV's mean"
    assert session_after.status == "idle", "the finished successor returned the lane to idle"
    assert journey.live_factory_calls == [], "nothing fell back to a live provider"
    assert journey.saver is None, "no in-memory stand-in was built on this lane"


def test_native_child_kill_replays_the_claimed_successor_once(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """A claimed command whose child died leaves ZERO guarded rows and replays."""
    scope = guarded_lane
    observations: list[tuple[str, str, str]] = []
    _recording_saver(monkeypatch, observations)
    journey, conversation_id = _journey(
        scope,
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        title="Native child-kill recovery",
    )
    task, origin = _park_the_copilot_plan_gate(scope, journey, conversation_id)
    with scope.sessions() as db:
        session = db.get(ConversationSession, origin.session_id)
        request = _open_request(db, task.id)
        payload = _confirm_payload(db, task, session, request)
    response = client.post(
        f"/api/tasks/{task.id}/decisions", json=payload, headers=authorized_client
    )
    assert response.status_code == 200, response.text
    successor_run_id = uuid.UUID(response.json()["resuming_run_id"])
    assert successor_run_id is not None, "the approval authorized no successor"
    approved = _guarded_view(scope, conversation_id)

    # The child claims the successor's command and dies before its put opens:
    # the abandoned lease still names it as the job's owner, and the guarded
    # chain stays exactly as the approval left it.
    claim = journey.claim_live_writer()
    assert claim is not None and str(claim.run_id) == str(successor_run_id), (
        "the successor's own command is the one the child holds"
    )
    with scope.sessions() as db:
        job = db.query(RunJob).filter_by(run_id=successor_run_id).one()
        assert job.owner_id == claim.worker_id, "the lease still names the dead child"
        assert db.get(Run, successor_run_id).status == "running", "the claim opened no lane"
    assert journey.drain() == [], "the killed child queued nothing new of its own"
    assert _guarded_view(scope, conversation_id) == approved, (
        "the killed child contributed no checkpoint, blob, write row or receipt"
    )

    # The replacement writer replays the SAME claim under its holder identity.
    assert journey.settle_live_writer(claim) is True, "the replayed writer settled nothing"
    settled = _guarded_view(scope, conversation_id)
    assert journey.worker_restarts >= 2, "the replacement boundary replaced the worker"
    assert len(settled["receipts"]) > len(approved["receipts"]) > 0, (
        "the replayed successor authored guarded receipts of its own"
    )
    assert settled["threads"] == approved["threads"] == {str(origin.session_id)}, (
        "the whole crash-and-replay stayed on the ONE root session thread"
    )
    new_rows = [row for row in settled["roots"] if row[2] not in approved["checkpoint_ids"]]
    assert new_rows and all(
        row[3] in settled["checkpoint_ids"] or row[3] == "None" for row in new_rows
    ), "the replayed chain continues from rows the schema still holds"
    head_checkpoint, head_receipt = _head(settled)
    assert head_checkpoint in settled["checkpoint_ids"], "the head is a persisted saver row"
    assert not _synthetic_head_id(head_checkpoint), "the head never names a synthetic cursor"
    assert head_receipt not in settled["checkpoint_ids"], (
        "the head pointer names a receipt row, never a checkpoint row"
    )
    assert head_checkpoint != _head(approved)[0], "the replayed successor moved the head once"

    # Exactly one successor and one grant survived the lost child: the replay
    # minted nothing a second time.
    with scope.sessions() as db:
        assert (
            db.query(Run)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .count()
            == 1
        ), "the lost ACK resumed on the same extending run"
        assert (
            db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        ), "a plan confirmation mints no grant: the successor carries the intent"
        task_after = db.get(TaskRecord, task.id)
    assert task_after.status == "completed", "the replayed successor reached its own END"
    assert json.loads(task_after.verified_steps_json) == ["compute"]
    ledger = journey.ledger()
    assert ledger["tasks"] == ledger["plans"] == ledger["decisions"] == 1
    assert ledger["step_attempts"] == ledger["operations"] == 1
    assert journey.live_factory_calls == []


def test_native_frozen_clock_expiry_and_stop_settle_the_wait_to_end(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """A frozen clock past the request's expiry refuses with zero writes; the
    stop settles the SAME wait to END and the accepted checkpoint stays real."""
    scope = guarded_lane
    journey, conversation_id = _journey(
        scope,
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        title="Native expiry",
    )
    task, origin = _park_the_copilot_plan_gate(scope, journey, conversation_id)
    parked = _guarded_view(scope, conversation_id)
    frozen_now = datetime.now(UTC)

    with scope.sessions() as db:
        request = _open_request(db, task.id)
        session = db.get(ConversationSession, origin.session_id)
        expires_at = request.expires_at
        if expires_at.tzinfo is None or expires_at.utcoffset() is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        advanced = expires_at + timedelta(days=1)

        # The clock moved PAST the request's own recorded expiry: the door
        # refuses, the wait stays OPEN and the durable ledger does not move.
        with pytest.raises(TaskDecisionError) as refused:
            apply_task_decision_v2(
                db,
                principal_id=task.initiator_id,
                task_id=task.id,
                command=_stop_command(db, task, session, request, action="stop_task"),
                now=advanced,
            )
        assert refused.value.code == "request_expired", (
            "the refusal is not the expiry the recorded request names"
        )
        db.rollback()
        assert _open_request(db, task.id).request_id == request.request_id
        assert db.get(ConversationSession, origin.session_id).status == "waiting"

    assert _guarded_view(scope, conversation_id) == parked, (
        "the expired command wrote no receipt, checkpoint, blob or write row"
    )

    # The person's stop settles that SAME request: no grant, no successor.
    with scope.sessions() as db:
        request = _open_request(db, task.id)
        session = db.get(ConversationSession, origin.session_id)
        settled = apply_task_decision_v2(
            db,
            principal_id=task.initiator_id,
            task_id=task.id,
            command=_stop_command(db, task, session, request, action="stop_task"),
            now=frozen_now,
        )
        db.commit()
        assert settled.grant_id is None, "the stop granted old work back"
        assert settled.resuming_run_id is None, "the stop dispatched a successor"
        assert db.get(TaskRecord, task.id).status == "cancelled"
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(task_id=task.id, state="open")
            .filter(TaskDecisionRecord.schema_version == 2)
            .count()
            == 0
        ), "the stop left its request open"

    # The wait-to-END disposition the delivery hook runs for the settled wait.
    with scope.sessions() as db:
        session = db.get(ConversationSession, origin.session_id)
        cursor = reconcile_wait_to_end(
            db,
            owner=SessionOwner(
                session.id,
                session.epoch,
                session.owner_run_id,
                session.owner_fence,
            ),
            task_id=task.id,
            run_id=origin.id,
        )
        db.commit()
        assert cursor.stage == "finished" and str(cursor.task_id) == str(task.id)
        after = _guarded_view(scope, conversation_id)
        session_row = db.get(ConversationSession, origin.session_id)
        receipts = (
            db.query(SessionCheckpointReceipt)
            .filter_by(session_id=session_row.id)
            .all()
        )
        wait_to_end = [
            row for row in receipts if row.checkpoint_id == f"task-wait-to-end:{task.id}"
        ]
        assert len(wait_to_end) == 1, "the settled wait landed exactly one END receipt"
        assert wait_to_end[0].write_digest == "", "the END receipt carries no guarded write"
        assert session_row.accepted_head_id == wait_to_end[0].id, (
            "the head names the deterministic END cursor"
        )
        assert session_row.status == "idle", "the settled wait returned the lane to idle"
        assert db.get(Run, origin.id).status == "cancelled", "the parked run never settled"
        assert db.query(TaskGrantRecord).filter_by(task_id=task.id).count() == 0
        assert (
            db.query(TaskStepAttempt).filter_by(task_id=task.id).count()
            == db.query(ToolOperation).filter_by(conversation_id=uuid.UUID(conversation_id)).count()
            == 0
        ), "the settled wait resumed no old work"

    assert after["checkpoint_ids"] == parked["checkpoint_ids"], (
        "the disposition wrote no guarded checkpoint of its own: the receipt moves"
        " the head, the saver owns the chain"
    )
    assert after["threads"] == {str(origin.session_id)}
    accepted_checkpoint, accepted_head = _head(after)
    assert accepted_checkpoint in after["checkpoint_ids"], (
        "the accepted checkpoint is still a row the guarded saver persisted"
    )
    assert not _synthetic_head_id(accepted_checkpoint), (
        "the wait-to-END id moved the head pointer but never the accepted"
        " checkpoint pointer: the D10 invariant"
    )
    assert accepted_checkpoint == _head(parked)[0], "the END left the checkpoint alone"
    assert accepted_head != _head(parked)[1], "the END moved the head to the receipt"


def test_pinned_v6_allowance_snapshot_answers_the_head_contract(guarded_lane):
    """The maintained allowance helper's snapshot still validates at HEAD.

    :func:`_pinned_v6_configuration` is the helper
    :func:`test_persisted_allowance_count_cannot_grant_continuations` - the
    preserved PGALL allowance guard - builds its pinned snapshot from: a
    snapshot that predates this runtime's generation marker fails to validate
    against HEAD's :class:`ExecutionConfigV6` contract, and the guard raises
    before any allowance code runs.
    """
    payload = _pinned_v6_configuration(
        uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    )
    admitted = ExecutionConfigV6.model_validate_json(payload)
    assert admitted.runtime_generation == RUNTIME_GENERATION, (
        "the pinned snapshot names this runtime's generation, the marker the"
        " creation door writes"
    )
    assert admitted.graph_version == 6 and admitted.schema_version == 6


def test_task_plan_v3_for_each_stage_key_iteration_and_working_memory_postgres_replay(
    guarded_lane, monkeypatch, tmp_path
):
    """Verify TaskPlanV3 replan_horizon, for_each StageKey.iteration replay, and WorkingMemoryV1 on PostgreSQL."""
    import asyncio
    from types import SimpleNamespace

    from src.openship.auth.models import User
    from src.openship.capabilities.contracts import (
        AuthorizationContext,
        CapabilityRef,
        ToolInvocationContext,
    )
    from src.openship.capabilities.definitions import (
        TOOL_HANDLER_OVERRIDES,
        get_tool_definition_by_id,
    )
    from src.openship.chat.models import Conversation, Message
    from src.openship.execution.gateway import ToolGateway
    from src.openship.providers.contracts import (
        AdapterOptions,
        PinnedProviderConfig,
        ProviderCapabilities,
        ProviderTurnResult,
        RunLimits,
        RunModelConfig,
        ToolCall,
    )
    from src.openship.providers.control import InvocationControl
    from src.openship.providers.errors import ProviderError
    from src.openship.runs.nodes.execution import build_nodes as build_execution_nodes
    from src.openship.runs.nodes.interpretation import (
        build_nodes as build_interpretation_nodes,
    )
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.nodes.reasoning import build_nodes as build_reasoning_nodes
    from src.openship.runs.queue import Claim
    from src.openship.runs.sessions.models import SessionStageRecord
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.tasks.allowances import TaskAllowanceRecord
    from src.openship.runs.tasks.contracts import TaskContext
    from src.openship.runs.tasks.memory import read_working_memory
    from src.openship.runs.tasks.v6_contracts import (
        ConversationEpisodeLimits,
        TaskPlanV3,
        read_canonical_plan,
    )
    from src.openship.sandboxes.profile_schema import catalog_digest
    from src.openship.sandboxes.profiles import reset_runtime_catalog, runtime_catalog
    from src.openship.tools.web_fetch.contracts import (
        WebFetchEnvelope,
        WebFetchObservation,
    )

    scope = guarded_lane
    reset_runtime_catalog()
    monkeypatch.setattr(settings, "artifact_storage_id", "test-store")
    monkeypatch.setattr(settings, "artifact_root", tmp_path / "artifacts")

    def _cap_ref(cap_id: str) -> CapabilityRef:
        manifest = get_tool_definition_by_id(cap_id).manifest
        return CapabilityRef(
            id=manifest.id,
            version=manifest.version,
            manifest_digest=manifest.manifest_digest,
        )

    search_ref = _cap_ref("brave_web_search")
    fetch_ref = _cap_ref("web_fetch")
    goal = "Find cheap refurbished Dell laptops online"
    urls = [
        "https://deals.example/pg-dell-0",
        "https://deals.example/pg-dell-1",
        "https://deals.example/pg-dell-2",
    ]
    suffix = uuid.uuid4().hex[:8]
    catalog = runtime_catalog()

    with scope.sessions() as db:
        user = User(
            username=f"pg_v3_{suffix}",
            email=f"pg_v3_{suffix}@test",
            password_hash="x",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name=f"pg_v3_{suffix}")
        db.add(project)
        db.flush()
        conversation = Conversation(
            user_id=user.id, project_id=project.id, title="pg-v3-adaptive"
        )
        db.add(conversation)
        db.flush()
        session = ConversationSession(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            status="active",
            input_frontier=1,
        )
        db.add(session)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session.id,
            graph_thread_id=str(session.id),
            status="running",
            kind="chat",
            graph_version=6,
            fence=1,
            attempt=1,
            execution_configuration="{}",
        )
        db.add(run)
        db.flush()
        db.add(
            RunJob(
                run_id=run.id,
                fence=1,
                owner_id="pg-v3-worker",
                lease_until=datetime.now(UTC) + timedelta(minutes=5),
            )
        )
        message = Message(
            conversation_id=conversation.id,
            role="user",
            content=goal,
            created_at=datetime.now(UTC),
            run_id=run.id,
        )
        db.add(message)
        db.flush()
        execution = ExecutionConfigV6(
            runtime_generation=RUNTIME_GENERATION,
            session_id=session.id,
            session_epoch=1,
            input_frontier=1,
            allowed_capabilities=(search_ref, fetch_ref),
            aws_read_catalog_digest="a" * 64,
            task_context=TaskContext(
                root_run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
                scope="conversation",
                mode="auto",
                graph_version=6,
                original_intent=goal,
            ),
            profile_catalog=catalog,
            profile_catalog_digest=catalog_digest(catalog),
            episode_limits=ConversationEpisodeLimits(
                max_plan_steps=8,
                max_tool_calls=4,
                max_model_turns=16,
                max_generation_attempts=20,
                max_output_tokens=16_000,
            ),
        )
        run.execution_configuration = execution.model_dump_json()
        session.owner_run_id = run.id
        session.owner_fence = 1
        db.commit()

        user_id = user.id
        project_id = project.id
        conv_id = conversation.id
        session_id = session.id
        run_id = run.id
        message_id = message.id

    claim = Claim(
        run_id=run_id,
        fence=1,
        lease_until=datetime.now(UTC) + timedelta(minutes=5),
        worker_id="pg-v3-worker",
        user_id=user_id,
    )
    model_cfg = RunModelConfig(
        schema_version=1,
        primary=PinnedProviderConfig(
            id="primary-pg",
            label="Primary",
            adapter="openai",
            model="gpt-5-mini",
            endpoint="https://example.invalid/v1",
            api_version="chat-completions",
            credential_ref="TEST",
            capabilities=ProviderCapabilities(
                streaming=True,
                usage_reporting=True,
                context_tokens=32_768,
                max_output_tokens=4_096,
                tool_calls=True,
            ),
            adapter_options=AdapterOptions(
                adapter="openai", output_limit_parameter="max_tokens"
            ),
            profile_revision="r" * 64,
        ),
        fallbacks=(),
        limits=RunLimits(),
    )

    frontier_1 = {
        "goal": goal,
        "summary": "Frontier 1: web search for Dell laptops.",
        "constraints": [],
        "milestones": [
            {"id": "m1", "title": "Search", "phase": "explore", "status": "active"},
            {"id": "m2", "title": "Fetch", "phase": "inspect", "status": "pending"},
            {"id": "m3", "title": "Synthesize", "phase": "synthesize", "status": "pending"},
        ],
        "steps": [
            {
                "id": "s1",
                "title": "Search web",
                "milestone_id": "m1",
                "capability": "brave_web_search",
                "runtime_params": {"query": "cheap refurbished Dell laptop"},
                "dependencies": [],
                "output_aliases": [],
                "reviewed_checks": [],
            }
        ],
    }
    frontier_2 = {
        "goal": goal,
        "summary": "Frontier 2: bounded for_each web_fetch over search URLs.",
        "constraints": [],
        "milestones": [
            {
                "id": "m1",
                "title": "Search",
                "phase": "explore",
                "status": "completed",
                "archived_step_ids": ["s1"],
            },
            {"id": "m2", "title": "Fetch", "phase": "inspect", "status": "active"},
            {"id": "m3", "title": "Synthesize", "phase": "synthesize", "status": "pending"},
        ],
        "steps": [
            {
                "id": "s2",
                "title": "Fetch candidate URLs",
                "milestone_id": "m2",
                "capability": "web_fetch",
                "dependencies": ["s1"],
                "runtime_params": {"max_chars": 2048},
                "execution_mode": "for_each",
                "for_each": {
                    "source_step_id": "s1",
                    "items_path": "$.results[*].url",
                    "item_binding": {"url": "$item"},
                    "max_items": 5,
                    "on_item_error": "skip",
                },
                "output_aliases": [],
                "reviewed_checks": [],
            }
        ],
    }
    draft_iter = iter([frontier_1, frontier_2])
    assess_iter = iter(
        [
            {"action": "continue", "reason": "Search complete; replan fetch frontier."},
            {"action": "synthesize_answer", "reason": "All 3 listings verified."},
        ]
    )
    fetch_counts = {url: 0 for url in urls}
    crash_armed = {"flag": True}
    gateway = ToolGateway(scope.sessions)

    async def _fetch_handler(arguments, _context, _control):
        fetch_counts[arguments.url] += 1
        return WebFetchEnvelope(
            status="succeeded",
            observation=WebFetchObservation(
                url=arguments.url,
                status_code=200,
                title=f"Dell PG ({arguments.url.rsplit('-', 1)[-1]})",
                text_snippet=f"Dell Latitude $349 at {arguments.url}",
                truncated=False,
            ),
        )

    def _dispatch(*, logical_call_id, ref, arguments, inputs, task_step_context=None):
        if (
            crash_armed["flag"]
            and task_step_context
            and task_step_context.get("step_id") == "s2"
            and task_step_context.get("iteration") == 2
        ):
            crash_armed["flag"] = False
            raise ProviderError("lease_lost", safe_message="simulated pg worker crash")
        if ref.id == "brave_web_search":
            op_id = uuid.uuid4()
            payload = {
                "query": arguments.get("query", ""),
                "results": [
                    {"title": f"Dell {i}", "url": url, "snippet": f"Snippet {i}"}
                    for i, url in enumerate(urls)
                ],
            }
            encoded_res = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            encoded_args = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
            with scope.sessions() as db:
                db.add(
                    ToolOperation(
                        id=op_id,
                        run_id=run_id,
                        project_id=project_id,
                        conversation_id=conv_id,
                        principal_id=user_id,
                        logical_call_id=logical_call_id,
                        capability_id=ref.id,
                        capability_version=ref.version,
                        manifest_digest=ref.manifest_digest,
                        arguments_digest=hashlib.sha256(encoded_args.encode()).hexdigest(),
                        request_digest=hashlib.sha256(encoded_args.encode()).hexdigest(),
                        arguments_json=encoded_args,
                        configuration_revision="rev1",
                        execution_bundle_digest=hashlib.sha256(b"bundle").hexdigest(),
                        status="succeeded",
                        result_json=encoded_res,
                        result_digest=hashlib.sha256(encoded_res.encode()).hexdigest(),
                        output_artifact_ids="[]",
                    )
                )
                db.commit()
            return {"operation_id": str(op_id), "status": "succeeded", "result": payload}
        inv_ctx = ToolInvocationContext(
            authorization=AuthorizationContext(
                principal_id=user_id,
                project_id=project_id,
                conversation_id=conv_id,
                action="execute_tool",
                target_id=str(run_id),
            ),
            execution=execution,
            credential_resolver=lambda _name: None,
            session_factory=scope.sessions,
        )
        return asyncio.run(
            gateway.execute_tool(
                claim=claim,
                context=inv_ctx,
                logical_call_id=logical_call_id,
                ref=ref,
                arguments=arguments,
                inputs=inputs,
                task_step_context=task_step_context,
                control=InvocationControl(),
            )
        )

    clients = SimpleNamespace(
        interpret=lambda _req: SimpleNamespace(
            text=json.dumps(
                {
                    "assessment": {
                        "classification": "task",
                        "failure": "none",
                        "explanation": "Search and inspect Dell laptop listings.",
                        "evidence_refs": [],
                        "missing_information": [],
                    }
                }
            )
        ),
        draft_plan=lambda _req: SimpleNamespace(
            text=json.dumps({"plan": next(draft_iter)})
        ),
        step_turn=lambda _req: ProviderTurnResult(
            text="",
            tool_calls=(
                ToolCall(
                    provider_call_id="call_pg_search",
                    name="brave_web_search",
                    arguments={"query": "cheap refurbished Dell laptop"},
                ),
            ),
            selected_profile_id="primary-pg",
            finish_reason="tool_calls",
        ),
        assess_next=lambda _req: SimpleNamespace(text=json.dumps(next(assess_iter))),
        synthesize_answer=lambda _req: SimpleNamespace(
            text="Verified 3 Dell deals: " + ", ".join(urls)
        ),
        dispatch=_dispatch,
    )

    def runtime_factory():
        return SessionRuntime(
            owner=SimpleNamespace(stop=lambda: False),
            claim=claim,
            execution=execution,
            model_config=model_cfg,
            session_factory=scope.sessions,
            clients=clients,
            run_id=run_id,
        )

    TOOL_HANDLER_OVERRIDES["web_fetch"] = _fetch_handler
    try:
        interp_nodes = build_interpretation_nodes(runtime_factory=runtime_factory)
        plan_nodes = build_planning_nodes(runtime_factory=runtime_factory)
        exec_nodes = build_execution_nodes(runtime_factory=runtime_factory)
        reason_nodes = build_reasoning_nodes(runtime_factory=runtime_factory)

        state = {
            "entries": [
                {
                    "id": str(uuid.uuid4()),
                    "sequence": 0,
                    "provenance": {
                        "kind": "message",
                        "record_id": str(message_id),
                        "run_id": str(run_id),
                    },
                    "message": {"role": "user", "content": goal},
                }
            ],
            "task_cursor": {},
        }
        state.update(interp_nodes["interpret"](state))
        assert state["cursor"]["stage"] == "task"

        # Frontier 1: draft_plan -> publish_plan (auto) -> s1 (search) -> verify -> assess_next -> replan
        state.update(plan_nodes["draft_plan"](state))
        pub1 = plan_nodes["publish_plan"](state)
        assert pub1["cursor"]["stage"] == "task_step"
        state.update(pub1)

        s1_step = exec_nodes["task_step"](state)
        state["entries"] = [*state["entries"], *s1_step["entries"]]
        state["task_cursor"] = s1_step["task_cursor"]
        s1_disp = exec_nodes["dispatch"](state)
        state["entries"] = [*state["entries"], *s1_disp["entries"]]
        state["task_cursor"] = s1_disp["task_cursor"]
        state["task_cursor"] = exec_nodes["verify"](state)["task_cursor"]

        assessed_1 = reason_nodes["assess_next"](state)
        assert assessed_1["cursor"]["stage"] == "draft_plan"
        state.update(assessed_1)

        # Frontier 2: replan_horizon -> publish_plan (archives s1 cleanly) -> for_each s2 crashes on iter 2
        state.update(plan_nodes["draft_plan"](state))
        pub2 = plan_nodes["publish_plan"](state)
        assert pub2["cursor"]["stage"] == "task_step"
        state.update(pub2)

        pre_crash_cursor = dict(state["task_cursor"])
        s2_step_1 = exec_nodes["task_step"](state)
        state["task_cursor"] = s2_step_1["task_cursor"]
        with pytest.raises(ProviderError) as crash_exc:
            exec_nodes["dispatch"](state)
        assert crash_exc.value.code == "lease_lost"
        assert fetch_counts == {urls[0]: 1, urls[1]: 1, urls[2]: 0}

        task_id = uuid.UUID(str(state["task_id"]))
        with scope.sessions() as db:
            task_mid = db.get(TaskRecord, task_id)
            assert task_mid is not None
            mid_memory = read_working_memory(task_mid)
            assert [f.iteration for f in mid_memory.findings] == [0, 1]
            # Roll back pre-crash unsettled reservation for iter 2 before replay.
            allowance = db.get(TaskAllowanceRecord, task_id)
            assert allowance is not None
            consumed = json.loads(allowance.consumed_json)
            consumed["tool_calls"] = 3
            allowance.consumed_json = json.dumps(consumed, sort_keys=True)
            usage = json.loads(allowance.usage_json)
            usage["tool_calls"] = 3
            usage[f"run:{run_id}"]["tool_calls"] = 3
            allowance.usage_json = json.dumps(usage, sort_keys=True)
            db.commit()

        # Replay on PostgreSQL: iterations 0 & 1 load from SessionStageRecord; only iter 2 invokes web_fetch!
        state["task_cursor"] = pre_crash_cursor
        state["task_cursor"] = exec_nodes["task_step"](state)["task_cursor"]
        state["task_cursor"] = exec_nodes["dispatch"](state)["task_cursor"]
        state["task_cursor"] = exec_nodes["verify"](state)["task_cursor"]
        assert fetch_counts == {urls[0]: 1, urls[1]: 1, urls[2]: 1}

        assessed_2 = reason_nodes["assess_next"](state)
        assert assessed_2["cursor"]["stage"] == "synthesize_answer"
        synthesized = reason_nodes["synthesize_answer"](state)
        assert synthesized["finish_reason"] == "verified"
        assert all(url in synthesized["assistant_response"] for url in urls)

        with scope.sessions() as db:
            task_final = db.get(TaskRecord, task_id)
            assert task_final is not None
            assert task_final.current_revision == 2
            assert task_final.status == "completed"
            final_mem = read_working_memory(task_final)
            assert [f.source_url for f in final_mem.findings] == urls
            assert [f.iteration for f in final_mem.findings] == [0, 1, 2]
            plan_rows = (
                db.query(TaskPlanRecord)
                .filter_by(task_id=task_id)
                .order_by(TaskPlanRecord.revision.asc())
                .all()
            )
            assert [row.revision for row in plan_rows] == [1, 2]
            rev2_plan = read_canonical_plan(plan_rows[1])
            assert isinstance(rev2_plan, TaskPlanV3)
            assert rev2_plan.milestones[0].archived_step_ids == ("s1",)
            iter_stages = (
                db.query(SessionStageRecord)
                .filter_by(session_id=session_id)
                .all()
            )
            refs_text = "\n".join(row.result_reference or "" for row in iter_stages)
            assert '"delta"' in refs_text
            assert all(url in refs_text for url in urls)
    finally:
        TOOL_HANDLER_OVERRIDES.clear()
