"""PostgreSQL v6 deliverable-continuity journey: one extending ``run_id`` over four turns.

Composes the SQLite journey script (:data:`tests.test_v6_deliverable_journey._CONTINUITY_SCRIPT`)
over the owned PostgreSQL planning-v2 lane, so the same four turns - discussion,
plan approval plus self-repair, a follow-up that reads the committed CSV, and a
re-plan at revision 2 under another sandbox profile - are checked against the
Postgres durability gates (thread ownership, checkpoint receipts).

.. warning::
    The repair leg is pinned on environment-independent durable facts (the failed
    attempt's ``exit_code``, the repair re-dispatch, the final attempt's committed
    outputs). The outcome vocabulary ``python_exception`` is redaction-dependent:
    it needs a working ``rayloc redact``, so it is asserted nowhere here.
"""

from __future__ import annotations

import json
import os
import sys
import uuid

import pytest
from sqlalchemy import text as sa_text

from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import ProviderAttempt, Run, RunJob
from src.openship.runs.sessions.models import ConversationSession, SessionStageRecord
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.models import TaskPlanRecord, TaskRecord
from src.openship.runs.tasks.v6_contracts import read_canonical_plan
from tests.fixtures.planning_v2.native_journey import NativeJourney
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    open_pg_scope,
    require_lane,
)
from tests.test_v6_deliverable_journey import (
    _CONTINUITY_SCRIPT,
    _WAGES_CSV,
    _stage_input_receipts,
)
from tests.test_v6_native_waits import _open_request

pytestmark = [pytest.mark.postgres, pytest.mark.owned_planning_v2_scope]


def _require_pg_url() -> str:
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the PostgreSQL planning-v2 lane is not selected")
    return os.environ.get("TEST_POSTGRES_URL", "")


@pytest.fixture
def guarded_lane(monkeypatch, client, tmp_path):
    """One owned schema holding the application AND the guarded saver."""
    with open_pg_scope(_require_pg_url(), workdir=tmp_path) as scope:
        monkeypatch.setattr(settings, "database_url", scope.sql_url)
        monkeypatch.setattr("src.openship.database.session.SessionLocal", scope.sessions)
        monkeypatch.setattr("src.openship.runs.routes.SessionLocal", scope.sessions)
        monkeypatch.setattr("src.openship.events.fanout.SessionLocal", scope.sessions)
        yield scope


def _confirm_pg_plan(client, authorized_client, scope, *, conversation_id, run_id):
    """Answer the run's open schema-2 decision through the Postgres scope.

    ``allowance_revision`` is the ledger's CURRENT revision read at the moment of
    the confirm - :mod:`src.openship.runs.tasks.v6_decisions` compares it against
    the durable :class:`TaskAllowanceRecord` row and refuses any other value
    (``revision_stale``). A second plan revision on the SAME run has advanced it,
    so it is never the revision captured when the plan was proposed.
    """
    with scope.sessions() as db:
        task = db.query(TaskRecord).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        session = db.query(ConversationSession).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        request = _open_request(db, task.id)
        allowance = db.query(TaskAllowanceRecord).filter_by(task_id=request.task_id).one_or_none()
        payload = {
            "schema_version": 2,
            "client_request_id": str(uuid.uuid4()),
            "request_id": str(request.request_id),
            "session_id": str(session.id),
            "epoch": int(session.epoch),
            "task_id": str(request.task_id),
            "originating_run_id": run_id,
            "plan_revision": int(request.plan_revision),
            "expected_digest": request.expected_digest,
            "allowance_revision": int(allowance.revision) if allowance is not None else 1,
            "action": "confirm",
        }
        task_id = task.id
    response = client.post(f"/api/tasks/{task_id}/decisions", json=payload, headers=authorized_client)
    assert response.status_code == 200, response.text
    return uuid.UUID(response.json()["resuming_run_id"])


def test_one_run_extends_across_four_turns_and_publishes_its_deliverables_postgres(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """One run_id, one session thread, four turns, three committed deliverables."""
    scope = guarded_lane
    rayloc_dir = tmp_path / "rayloc-bin"
    rayloc_dir.mkdir(parents=True, exist_ok=True)
    rayloc_bin = rayloc_dir / "rayloc"
    rayloc_bin.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n",
        encoding="utf-8",
    )
    rayloc_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{rayloc_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: _CONTINUITY_SCRIPT,
    )
    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ordinary-two-turns",
        tools=True,
        session_factory=scope.sessions,
        checkpointer=None,
    )
    journey.enable_sandbox()
    journey.set_agent_mode("copilot", expected_revision=1)
    conversation_id = journey.create_conversation(title="Deliverable continuity (postgres)")
    wages_id = journey.upload_csv("wages-raw.csv", _WAGES_CSV)

    run_id = journey.submit_turn("Discuss the wage table")
    assert journey.drain() == [True]

    assert journey.submit_turn("Publish wages.csv and averages.json", artifact_ids=[wages_id]) == run_id
    assert journey.drain() == [True]
    assert _confirm_pg_plan(client, authorized_client, scope, conversation_id=conversation_id, run_id=run_id) == uuid.UUID(run_id)
    assert journey.drain() == [True]

    with scope.sessions() as db:
        csv_rows = (
            db.query(Artifact)
            .filter_by(
                conversation_id=uuid.UUID(conversation_id),
                kind="analysis_output",
                display_name="wages.csv",
                status="ready",
            )
            .order_by(Artifact.created_at)
            .all()
        )
        session_row = db.query(ConversationSession).filter_by(conversation_id=uuid.UUID(conversation_id)).one()
        stage_keys_before_t3 = frozenset(
            row.stage_key
            for row in db.query(SessionStageRecord).filter_by(session_id=session_row.id).all()
        )
    assert len(csv_rows) == 1, f"csv publishes: {[(str(a.id), a.status, a.media_type) for a in csv_rows]}"
    committed_csv = csv_rows[0]
    csv_id = str(committed_csv.id)
    assert csv_id != wages_id
    assert journey.attach_artifact(csv_id) == 1
    assert journey.submit_turn("What is the mean wage?", artifact_ids=[csv_id]) == run_id
    assert journey.drain() == [True]

    # 1c: turn 3's stage requests carried the committed CSV's identity on Postgres
    # too - read from the durable ledger rows, never from client bookkeeping.
    with scope.sessions() as db:
        t3_receipts = _stage_input_receipts(
            db, session_id=session_row.id, exclude_keys=stage_keys_before_t3
        )
    assert t3_receipts, "turn 3 committed no stage-input receipt"
    t3_refs = {str(ref.id): ref.sha256 for receipt in t3_receipts for ref in receipt.catalog.artifact_refs}
    assert csv_id in t3_refs, f"turn 3 catalog refs: {sorted(t3_refs)}"
    assert t3_refs[csv_id] == committed_csv.sha256

    assert journey.submit_turn("Chart the retained wage table", artifact_ids=[csv_id]) == run_id
    assert journey.drain() == [True]
    assert _confirm_pg_plan(client, authorized_client, scope, conversation_id=conversation_id, run_id=run_id) == uuid.UUID(run_id)
    assert journey.drain() == [True]

    cid = uuid.UUID(conversation_id)
    with scope.sessions() as db:
        runs = db.query(Run).filter_by(conversation_id=cid).all()
        sessions = db.query(ConversationSession).filter_by(conversation_id=cid).all()
        jobs = db.query(RunJob).filter_by(run_id=uuid.UUID(run_id)).all()
        tasks = db.query(TaskRecord).filter_by(conversation_id=cid).all()
        plan_rows = db.query(TaskPlanRecord).filter_by(run_id=uuid.UUID(run_id)).order_by(TaskPlanRecord.revision).all()
        attempts = db.query(ProviderAttempt).filter_by(run_id=uuid.UUID(run_id)).order_by(ProviderAttempt.ordinal).all()
        messages = (
            db.query(Message)
            .filter_by(conversation_id=cid, role="assistant")
            .order_by(Message.created_at)
            .all()
        )
        published = {
            artifact.display_name: artifact
            for artifact in db.query(Artifact)
            .filter_by(
                conversation_id=cid,
                kind="analysis_output",
                status="ready",
            )
            .all()
        }
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=cid)
            .order_by(ToolOperation.created_at)
            .all()
        )

    assert len(runs) == 1 and len(sessions) == 1
    assert str(runs[0].id) == run_id
    assert runs[0].status == "completed"
    assert runs[0].graph_thread_id == str(sessions[0].id)
    assert sessions[0].status == "idle"

    # The lane runs the guarded Postgres saver in place of the harness checkpointer
    # (``checkpointer=None``), so the client-side thread capture is not filled here;
    # thread ownership is asserted from the durable checkpoint rows below instead.

    assert len(jobs) == 1
    assert jobs[0].dispatch_generation > 1
    assert len(tasks) == 1
    task = tasks[0]
    assert task.status == "completed"
    assert task.current_revision == 2

    assert [row.revision for row in plan_rows] == [1, 2]
    rev1 = read_canonical_plan(plan_rows[0])
    rev2 = read_canonical_plan(plan_rows[1])
    assert rev1 is not None and rev2 is not None
    assert [step.id for step in rev1.steps] == ["read", "analyze"]
    assert [step.id for step in rev2.steps] == ["read", "analyze", "chart"]
    assert {"read", "analyze"} <= {step.id for step in rev2.steps}
    assert [s.profile_id for s in rev2.steps if s.id == "chart"] == ["devops-shell"]

    assert published["wages.csv"].status == "ready"
    assert published["wages.csv"].media_type == "text/csv"
    assert published["averages.json"].status == "ready"
    assert published["averages.json"].media_type == "application/json"
    assert published["chart.png"].status == "ready"
    assert published["chart.png"].media_type == "image/png"

    assert len(messages) == 4
    assert len({m.id for m in messages}) == 4
    assert all(str(m.run_id) == run_id for m in messages)
    assert [a.ordinal for a in attempts] == list(range(1, len(attempts) + 1))
    assert len({a.fence for a in attempts}) >= 4

    assert [op.status for op in operations] == ["failed", "succeeded", "succeeded", "succeeded"]
    failed_leg = json.loads(operations[0].result_json)
    assert failed_leg["exit_code"] == 1, f"failed leg envelope keys: {sorted(failed_leg)}"

    with scope.engine.connect() as conn:
        thread_rows = conn.execute(sa_text("SELECT thread_id FROM checkpoints")).fetchall()
        checkpoint_count = conn.execute(sa_text("SELECT COUNT(*) FROM checkpoints")).scalar_one()
        receipts = conn.execute(sa_text("SELECT COUNT(*) FROM session_checkpoint_receipts")).scalar_one()
    assert {str(row[0]) for row in thread_rows} == {str(sessions[0].id)}
    assert checkpoint_count >= 4, f"one thread must accumulate a checkpoint per turn: {checkpoint_count}"
    assert receipts > 0
