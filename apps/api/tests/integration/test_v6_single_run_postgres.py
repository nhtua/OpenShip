"""PostgreSQL migration preflights and single-run v6 continuity suite."""

from __future__ import annotations

import json
import os
import sys
import uuid

import pytest
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text as sa_text

from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.config import settings
from src.openship.runs.models import Event, Run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.models import TaskRecord
from src.openship.runs.transcript import commit_public_response
from src.openship.workspace.models import Project
from tests.fixtures.planning_v2.native_journey import NativeJourney
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    migrate_scope,
    open_pg_scope,
    require_lane,
)
from tests.test_v6_native_waits import WAGES_CSV, _confirm_payload, _open_request

pytestmark = [pytest.mark.postgres, pytest.mark.owned_planning_v2_scope]

_PG_PYTHON_SOURCE = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "rows = list(csv.DictReader((Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv')"
    ".read_text(encoding='utf-8').splitlines()))\n"
    "values = [int(row['wage']) for row in rows]\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
    "(out / 'result.json').write_text(json.dumps({'avg_wage': sum(values) / len(values)}), "
    "encoding='utf-8')\n"
)

_PG_PLAN_JSON = json.dumps(
    {
        "plan": {
            "goal": "Compute the mean wage and write result.json under key avg_wage",
            "summary": "Run one python step over wages.csv and write result.json.",
            "constraints": [],
            "milestones": [
                {
                    "id": "m1",
                    "title": "Compute mean wage",
                    "phase": "act",
                    "status": "active",
                }
            ],
            "steps": [
                {
                    "id": "compute",
                    "title": "Compute mean wage",
                    "milestone_id": "m1",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["result.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "mean-wage",
                            "kind": "numeric_value",
                            "required": True,
                            "csv_input": "wages.csv",
                            "csv_column": "wage",
                            "csv_operation": "mean",
                            "json_path": ["avg_wage"],
                            "output_alias": "result.json",
                        }
                    ],
                }
            ],
        }
    }
)

_PG_CONTINUITY_SCRIPT = (
    {
        "expects": {"contains": ["Stage: interpret the admitted conversation turn"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "assessment": {
                            "classification": "informational",
                            "explanation": "Conversational question answered directly.",
                            "evidence_refs": [],
                            "missing_information": [],
                            "failure": "none",
                            "step_id": None,
                            "unknowns": [],
                            "risks": [],
                            "recommended_recovery_action": None,
                        }
                    }
                )
            ],
            "finish_reason": "stop",
            "usage": [300, 40, 340],
        },
    },
    {
        "expects": {"contains": ["First chat turn"]},
        "answer": {
            "parts": ["Turn 1 reply\nBasis: conversational"],
            "finish_reason": "stop",
            "usage": [250, 20, 270],
        },
    },
    {
        "expects": {"contains": ["Stage: interpret the admitted conversation turn"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "assessment": {
                            "classification": "task",
                            "explanation": "reasoning: multi-step — Compute wage mean over wages.csv.",
                            "evidence_refs": [],
                            "missing_information": [],
                            "failure": "none",
                            "step_id": None,
                            "unknowns": [],
                            "risks": [],
                            "recommended_recovery_action": None,
                        }
                    }
                )
            ],
            "finish_reason": "stop",
            "usage": [300, 40, 340],
        },
    },
    {
        "expects": {"contains": ["Stage: draft the executable plan for the admitted turn"]},
        "answer": {
            "parts": [_PG_PLAN_JSON],
            "finish_reason": "stop",
            "usage": [400, 150, 550],
        },
    },
    {
        "expects": {"tools_include": ["python_execute"]},
        "answer": {
            "tool_call": {
                "name": "python_execute",
                "arguments": {
                    "source": _PG_PYTHON_SOURCE,
                    "input_ids": {"wages.csv": "@upload:0"},
                    "output_media": {"result.json": "application/json"},
                },
            },
            "finish_reason": "tool_calls",
        },
    },
    {
        "expects": {"contains": ["Stage: synthesize final verified answer"]},
        "answer": {
            "parts": ["Turn 2 task reply"],
            "finish_reason": "stop",
            "usage": [250, 20, 270],
        },
    },
)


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


def _seed_identity(db, *, tag: str) -> tuple[User, Project, Conversation]:
    uid = uuid.uuid4()
    user = User(id=uid, username=f"u-{tag}-{uid.hex[:6]}", email=f"{tag}-{uid.hex[:6]}@test.local", password_hash="x")
    db.add(user)
    db.flush()
    project = Project(id=uuid.uuid4(), owner_user_id=user.id, name=f"p-{tag}")
    db.add(project)
    db.flush()
    conversation = Conversation(id=uuid.uuid4(), user_id=user.id, project_id=project.id, title=f"c-{tag}")
    db.add(conversation)
    db.flush()
    return user, project, conversation


def _index_names(engine, table: str) -> set[str]:
    return {idx["name"] for idx in sa_inspect(engine).get_indexes(table)}


def test_planning049_upgrade_and_downgrade_collision_preflights(tmp_path):
    """planning049 drops per-run message/exhaustion indexes and preflights colliding downgrades."""
    with open_pg_scope(_require_pg_url(), workdir=tmp_path, revision="planning048") as scope:
        with scope.sessions() as db:
            _, project, conv = _seed_identity(db, tag="mig")
            r1 = Run(id=uuid.uuid4(), conversation_id=conv.id, project_id=project.id, kind="chat", graph_version=6, status="completed")
            db.add(r1)
            db.commit()
            r1_id, conv_id = r1.id, conv.id

        up = migrate_scope(scope.sql_url, workdir=tmp_path, revision="planning049", command="upgrade")
        assert up.returncode == 0, up.stderr
        assert "ix_messages_run_id_role" not in _index_names(scope.engine, "messages")
        assert "uq_events_repair_exhausted_run" not in _index_names(scope.engine, "events")

        with scope.sessions() as db:
            m1 = Message(id=uuid.uuid4(), conversation_id=conv_id, run_id=r1_id, role="assistant", message_kind="primary", content="a")
            m2 = Message(id=uuid.uuid4(), conversation_id=conv_id, run_id=r1_id, role="assistant", message_kind="primary", content="b")
            db.add_all([m1, m2])
            db.commit()
            m2_id = m2.id

        blocked_down_msg = migrate_scope(scope.sql_url, workdir=tmp_path, revision="planning048", command="downgrade")
        assert blocked_down_msg.returncode != 0
        assert "planning049_cannot_restore_primary_message_uniqueness" in blocked_down_msg.stderr

        with scope.sessions() as db:
            db.delete(db.get(Message, m2_id))
            e1 = Event(id=uuid.uuid4(), conversation_id=conv_id, run_id=r1_id, sequence=1, type="task.repair_exhausted", payload="{}")
            e2 = Event(id=uuid.uuid4(), conversation_id=conv_id, run_id=r1_id, sequence=2, type="task.repair_exhausted", payload="{}")
            db.add_all([e1, e2])
            db.commit()
            e2_id = e2.id

        blocked_down_evt = migrate_scope(scope.sql_url, workdir=tmp_path, revision="planning048", command="downgrade")
        assert blocked_down_evt.returncode != 0
        assert "planning049_cannot_restore_exhaustion_uniqueness" in blocked_down_evt.stderr

        with scope.sessions() as db:
            db.delete(db.get(Event, e2_id))
            db.commit()

        down = migrate_scope(scope.sql_url, workdir=tmp_path, revision="planning048", command="downgrade")
        assert down.returncode == 0, down.stderr
        assert "ix_messages_run_id_role" in _index_names(scope.engine, "messages")
        assert "uq_events_repair_exhausted_run" in _index_names(scope.engine, "events")


def test_multi_message_and_multi_exhaustion_on_single_run(guarded_lane):
    """One run_id persists multiple frontier messages and multi-revision exhaustion events."""
    with guarded_lane.sessions() as db:
        _, project, conv = _seed_identity(db, tag="multi")
        session = ConversationSession(
            id=uuid.uuid4(), conversation_id=conv.id, project_id=project.id,
            epoch=1, graph_version=6, state_version=1, status="active",
        )
        db.add(session)
        db.flush()
        run = Run(id=uuid.uuid4(), conversation_id=conv.id, project_id=project.id, session_id=session.id, kind="chat", graph_version=6)
        db.add(run)
        db.flush()

        commit_public_response(db, session_id=session.id, conversation_id=conv.id, run_id=run.id, response="turn 1", input_frontier=0)
        commit_public_response(db, session_id=session.id, conversation_id=conv.id, run_id=run.id, response="turn 2", input_frontier=1)
        db.add_all([
            Event(id=uuid.uuid4(), conversation_id=conv.id, run_id=run.id, sequence=1, type="task.repair_exhausted", payload=json.dumps({"task": {"plan_revision": 1}})),
            Event(id=uuid.uuid4(), conversation_id=conv.id, run_id=run.id, sequence=2, type="task.repair_exhausted", payload=json.dumps({"task": {"plan_revision": 2}})),
        ])
        db.commit()

        msgs = db.query(Message).filter_by(run_id=run.id, role="assistant").all()
        assert {m.id for m in msgs} == {
            uuid.uuid5(session.id, f"run:{run.id}:frontier:0:final-response"),
            uuid.uuid5(session.id, f"run:{run.id}:frontier:1:final-response"),
        }
        assert db.query(Event).filter_by(run_id=run.id, type="task.repair_exhausted").count() == 2


def test_two_turn_and_wait_resume_postgres_continuity(guarded_lane, client, authorized_client, monkeypatch, tmp_path):
    """Turn 1 chat -> Turn 2 task -> Copilot plan wait -> resume all run on one run_id in Postgres."""
    scope = guarded_lane
    rayloc_dir = tmp_path / "rayloc-bin"
    rayloc_dir.mkdir(parents=True, exist_ok=True)
    rayloc_bin = rayloc_dir / "rayloc"
    rayloc_bin.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n", encoding="utf-8")
    rayloc_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{rayloc_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    monkeypatch.setattr("tests.fixtures.planning_v2.native_journey.load_script", lambda _s: _PG_CONTINUITY_SCRIPT)

    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path,
        scenario="native-wages", tools=True, session_factory=scope.sessions, checkpointer=None,
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Single-run PG continuity")
    journey.set_agent_mode("copilot")

    assert journey.submit("First chat turn")["status_code"] == 202
    assert journey.drain() == [True]

    journey.upload_csv("wages.csv", WAGES_CSV)
    assert journey.submit("Compute the mean wage and write result.json under key avg_wage")["status_code"] == 202
    assert journey.drain() == [True]

    cid = uuid.UUID(conversation_id)
    with scope.sessions() as db:
        runs = db.query(Run).filter_by(conversation_id=cid).all()
        assert len(runs) == 1
        origin = runs[0]
        origin_id = origin.id
        origin_session_id = origin.session_id
        task = db.query(TaskRecord).filter_by(conversation_id=cid).one()
        task_id = task.id
        session = db.get(ConversationSession, origin_session_id)
        assert origin.status == "waiting_plan" and session.status == "waiting"
        request = _open_request(db, task_id)
        payload = _confirm_payload(db, task, session, request)

    res = client.post(f"/api/tasks/{task_id}/decisions", json=payload, headers=authorized_client)
    assert res.status_code == 200, res.text
    assert uuid.UUID(res.json()["resuming_run_id"]) == origin_id
    assert journey.drain() == [True]

    with scope.sessions() as db:
        assert [r.id for r in db.query(Run).filter_by(conversation_id=cid).all()] == [origin_id]
        assert db.get(ConversationSession, origin_session_id).status == "idle"
        assert db.get(TaskRecord, task_id).status == "completed"
        assistant_msgs = db.query(Message).filter_by(conversation_id=cid, role="assistant").all()
        assert len(assistant_msgs) == 2
        assert {m.run_id for m in assistant_msgs} == {origin_id}
    with scope.engine.connect() as conn:
        threads = {str(r[0]) for r in conn.execute(sa_text("SELECT thread_id FROM checkpoints")).fetchall()}
        receipts = conn.execute(sa_text("SELECT COUNT(*) FROM session_checkpoint_receipts")).scalar_one()
    assert threads == {str(origin_session_id)} and receipts > 0
