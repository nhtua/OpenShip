"""SQLite v6 single-run continuity tests across chat, tasks, and Copilot waits.

Proves on a single ``run_id`` and ``session_id`` via :class:`NativeJourney`:
1. Turn 1 -> 2 -> 3 (chat -> task with clarification + plan_confirmation -> chat)
   executes on one ``Run`` and one ``ConversationSession`` thread.
2. ``ProviderAttempt.ordinal`` stays strictly monotonic past 4 calls across
   turns and wait-resume fences.
3. Multi-turn reply ``Message`` IDs (keyed by ``input_frontier``) and
   multi-revision ``task.repair_exhausted`` events (keyed by ``plan_revision``)
   persist cleanly on that single ``run_id``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace

from src.openship.chat.models import Message
from src.openship.runs.models import Event, ProviderAttempt, Run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskPlanRecord,
    TaskRecord,
)
from src.openship.runs.tasks.repair import _emit_repair_exhausted, _plan_revision_of
from src.openship.runs.transcript import commit_public_response
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

_CHART_PYTHON_SOURCE = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "rows = list(csv.DictReader((Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv')"
    ".read_text(encoding='utf-8').splitlines()))\n"
    "values = [int(row['wage']) for row in rows]\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
    "(out / 'chart-data.csv').write_text('city,wage\\n' + '\\n'.join("
    "f\"{r['city']},{r['wage']}\" for r in rows) + '\\n', encoding='utf-8')\n"
    "(out / 'chart.json').write_text(json.dumps({'avg_wage': sum(values) / len(values)}), "
    "encoding='utf-8')\n"
)

_DRAFT_PLAN_JSON = json.dumps(
    {
        "plan": {
            "goal": "Compute the mean wage and write chart.json under key avg_wage",
            "summary": "Run one python step over wages.csv and write chart.json.",
            "constraints": [],
            "milestones": [
                {"id": "m1", "title": "Compute and chart", "phase": "act", "status": "active"}
            ],
            "steps": [
                {
                    "id": "chart",
                    "title": "Draw the wage chart",
                    "milestone_id": "m1",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["chart-data.csv", "chart.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "mean-wage",
                            "kind": "numeric_value",
                            "required": True,
                            "csv_input": "wages.csv",
                            "csv_column": "wage",
                            "csv_operation": "mean",
                            "json_path": ["avg_wage"],
                            "output_alias": "chart.json",
                        }
                    ],
                }
            ],
        }
    }
)


def _interpret_entry(classification: str, explanation: str, missing: list[str] | None = None) -> dict:
    return {
        "expects": {"contains": ["Stage: interpret the admitted conversation turn"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "assessment": {
                            "classification": classification,
                            "explanation": f"reasoning: multi-step — {explanation}"
                            if classification == "task"
                            else explanation,
                            "evidence_refs": [],
                            "missing_information": missing or [],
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
    }


def _text_entry(contains: str, reply: str) -> dict:
    return {
        "expects": {"contains": [contains]},
        "answer": {
            "parts": [reply],
            "finish_reason": "stop",
            "usage": [250, 20, 270],
        },
    }


def _task_step_entry() -> dict:
    return {
        "expects": {"tools_include": ["python_execute"]},
        "answer": {
            "tool_call": {
                "name": "python_execute",
                "arguments": {
                    "source": _CHART_PYTHON_SOURCE,
                    "input_ids": {"wages.csv": "@upload:0"},
                    "output_media": {
                        "chart-data.csv": "text/plain",
                        "chart.json": "application/json",
                    },
                },
            },
            "finish_reason": "tool_calls",
        },
    }


_CONTINUITY_SCRIPT = (
    # Turn 1 (chat)
    _interpret_entry("informational", "Conversational question answered directly."),
    _text_entry("First chat turn", "Turn 1 reply\nBasis: conversational"),
    # Turn 2 (task: clarification wait -> draft_plan -> plan_confirmation wait -> step -> answer)
    _interpret_entry(
        "clarification",
        "Need sorting confirmation before drafting the plan.",
        missing=["confirm chart inclusion"],
    ),
    {
        "expects": {"contains": ["Stage: draft the executable plan for the admitted turn"]},
        "answer": {
            "parts": [_DRAFT_PLAN_JSON],
            "finish_reason": "stop",
            "usage": [400, 150, 550],
        },
    },
    _task_step_entry(),
    _text_entry("Stage: synthesize final verified answer", "Turn 2 task reply"),
    # Turn 3 (chat)
    _interpret_entry("informational", "Follow-up answered from conversation history."),
    _text_entry("Third chat turn", "Turn 3 reply\nBasis: conversational"),
)

_SINGLE_TASK_SCRIPT = (
    _interpret_entry("task", "Compute wage mean over wages.csv."),
    {
        "expects": {"contains": ["Stage: draft the executable plan for the admitted turn"]},
        "answer": {
            "parts": [_DRAFT_PLAN_JSON],
            "finish_reason": "stop",
            "usage": [400, 150, 550],
        },
    },
    _task_step_entry(),
    _text_entry("Stage: synthesize final verified answer", "Task completed."),
)


def _submit_open_decision(
    client,
    authorized_client,
    *,
    conversation_id: str,
    run_id: str,
    expected_kind: str,
    action: str,
    answer: str | None = None,
) -> dict:
    with TestSessionLocal() as db:
        run = db.get(Run, uuid.UUID(run_id))
        assert run is not None
        session = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
        req = (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=uuid.UUID(run_id), state="open", schema_version=2)
            .one_or_none()
        )
        if req is None:
            events = db.query(Event).filter_by(run_id=uuid.UUID(run_id)).order_by(Event.sequence).all()
            tasks = db.query(TaskRecord).filter_by(run_id=uuid.UUID(run_id)).all()
            plans = db.query(TaskPlanRecord).filter_by(run_id=uuid.UUID(run_id)).all()
            decs = db.query(TaskDecisionRecord).filter_by(run_id=uuid.UUID(run_id)).all()
            raise AssertionError(
                f"no open {expected_kind} decision; run.status={run.status}, "
                f"run.error_code={run.error_code}, session.status={session.status}, "
                f"tasks={[(t.status, t.current_revision, t.mode) for t in tasks]}, "
                f"plans={[(p.revision, p.status) for p in plans]}, "
                f"decs={[(d.kind, d.state) for d in decs]}, "
                f"events={[(e.type, e.payload) for e in events[-5:]]}"
            )
        assert req.kind == expected_kind
        allowance = db.query(TaskAllowanceRecord).filter_by(task_id=req.task_id).one_or_none()
        payload = {
            "schema_version": 2,
            "client_request_id": str(uuid.uuid4()),
            "request_id": str(req.request_id),
            "session_id": str(session.id),
            "epoch": int(session.epoch),
            "task_id": str(req.task_id),
            "originating_run_id": run_id,
            "plan_revision": int(req.plan_revision),
            "expected_digest": req.expected_digest,
            "allowance_revision": int(allowance.revision) if allowance is not None else 1,
            "action": action,
        }
        if answer is not None:
            payload["answer"] = answer
        task_id = req.task_id
    resp = client.post(f"/api/tasks/{task_id}/decisions", json=payload, headers=authorized_client)
    assert resp.status_code == 200, f"decision {action} refused: {resp.text}"
    return resp.json()


def test_single_run_chat_task_copilot_waits_and_monotonic_ordinals(
    client, authorized_client, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: _CONTINUITY_SCRIPT,
    )
    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns", tools=True
    )
    journey.enable_sandbox()
    journey.set_agent_mode("copilot", expected_revision=1)
    conversation_id = journey.create_conversation(title="Single-run continuity")
    wages_id = journey.upload_csv("wages.csv", "city,wage\nAustin,100\nBoston,120\n")

    # Turn 1: chat
    run_id = journey.submit_turn("First chat turn")
    assert journey.drain() == [True]

    # Turn 2: task -> clarification wait -> resume -> plan_confirmation wait -> confirm -> finish
    assert (
        journey.submit_turn(
            "Compute the mean wage and write chart.json under key avg_wage",
            artifact_ids=[wages_id],
        )
        == run_id
    )
    assert journey.drain() == [True]
    clarification_res = _submit_open_decision(
        client,
        authorized_client,
        conversation_id=conversation_id,
        run_id=run_id,
        expected_kind="clarification",
        action="answer",
        answer="Include all cities",
    )
    assert clarification_res["resuming_run_id"] is None

    assert journey.drain() == [True]
    confirm_res = _submit_open_decision(
        client,
        authorized_client,
        conversation_id=conversation_id,
        run_id=run_id,
        expected_kind="plan_confirmation",
        action="confirm",
    )
    assert confirm_res["resuming_run_id"] == run_id
    assert journey.drain() == [True]

    # Turn 3: chat
    assert journey.submit_turn("Third chat turn") == run_id
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        runs = db.query(Run).filter_by(conversation_id=uuid.UUID(conversation_id)).all()
        sessions = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .all()
        )
        decisions = (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=uuid.UUID(run_id), schema_version=2)
            .order_by(TaskDecisionRecord.created_at)
            .all()
        )
        attempts = (
            db.query(ProviderAttempt)
            .filter_by(run_id=uuid.UUID(run_id))
            .order_by(ProviderAttempt.ordinal)
            .all()
        )
        messages = (
            db.query(Message)
            .filter_by(conversation_id=uuid.UUID(conversation_id), role="assistant")
            .order_by(Message.created_at)
            .all()
        )

    assert len(runs) == 1
    assert len(sessions) == 1
    assert str(runs[0].id) == run_id
    assert runs[0].status == "completed"
    assert runs[0].session_id == sessions[0].id
    assert runs[0].graph_thread_id == str(sessions[0].id)
    assert sessions[0].status == "idle"
    assert set(journey.threads) == {str(sessions[0].id)}

    assert [(d.kind, d.state) for d in decisions] == [
        ("clarification", "confirmed"),
        ("plan_confirmation", "confirmed"),
    ]
    assert [a.ordinal for a in attempts] == list(range(1, 9))
    assert len({a.fence for a in attempts}) >= 4

    assert len(messages) == 3
    assert len({m.id for m in messages}) == 3
    assert all(str(m.run_id) == run_id for m in messages)
    assert [m.content for m in messages] == [
        "Turn 1 reply\nBasis: conversational",
        "Turn 2 task reply",
        "Turn 3 reply\nBasis: conversational",
    ]
    assert journey.script_consumed == len(_CONTINUITY_SCRIPT)
    assert journey.live_factory_calls == []


def test_multi_turn_message_ids_and_multi_revision_repair_exhausted(
    client, authorized_client, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: _SINGLE_TASK_SCRIPT,
    )
    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns", tools=True
    )
    journey.enable_sandbox()
    journey.set_agent_mode("auto")
    conversation_id = journey.create_conversation(title="Frontiers and repair revisions")
    wages_id = journey.upload_csv("wages.csv", "city,wage\nAustin,100\nBoston,120\n")
    run_id = journey.submit_turn(
        "Compute the mean wage and write chart.json under key avg_wage",
        artifact_ids=[wages_id],
    )
    assert journey.drain() == [True]

    run_uuid = uuid.UUID(run_id)
    conv_uuid = uuid.UUID(conversation_id)
    with TestSessionLocal() as db:
        run = db.get(Run, run_uuid)
        assert run is not None and run.session_id is not None
        if run.status != "completed":
            attempts = db.query(ProviderAttempt).filter_by(run_id=run_uuid).all()
            events = db.query(Event).filter_by(run_id=run_uuid).all()
            raise AssertionError(
                f"run.status={run.status}, error_code={run.error_code}, "
                f"attempts={[(a.ordinal, a.fence, a.outcome) for a in attempts]}, "
                f"events={[(e.type, e.payload) for e in events]}, "
                f"requests={journey.requests}, consumed={journey.script_consumed}"
            )
        session_uuid = run.session_id
        task = db.query(TaskRecord).filter_by(run_id=run_uuid).one()
        plan_rev1 = db.query(TaskPlanRecord).filter_by(task_id=task.id, revision=1).one()
        user_id = task.initiator_id
        task_id = task.id

        # Distinct input_frontier values produce distinct deterministic Message IDs on 1 run_id.
        m10 = commit_public_response(
            db,
            session_id=session_uuid,
            conversation_id=conv_uuid,
            run_id=run_uuid,
            response="Frontier 10 reply",
            input_frontier=10,
        )
        m10_replay = commit_public_response(
            db,
            session_id=session_uuid,
            conversation_id=conv_uuid,
            run_id=run_uuid,
            response="Frontier 10 reply",
            input_frontier=10,
        )
        m11 = commit_public_response(
            db,
            session_id=session_uuid,
            conversation_id=conv_uuid,
            run_id=run_uuid,
            response="Frontier 11 reply",
            input_frontier=11,
        )
        db.commit()
        assert m10.id == m10_replay.id
        assert m10.id == uuid.uuid5(session_uuid, f"run:{run_uuid}:frontier:10:final-response")
        assert m11.id == uuid.uuid5(session_uuid, f"run:{run_uuid}:frontier:11:final-response")
        assert m10.id != m11.id
        assert (m10.provenance.run_id, m11.provenance.run_id) == (run_uuid, run_uuid)
        assert {
            m.id for m in db.query(Message).filter_by(run_id=run_uuid, role="assistant").all()
        } >= {m10.id, m11.id}

        plan_json = plan_rev1.plan_json

    invocation = SimpleNamespace(
        session_factory=TestSessionLocal,
        claim=SimpleNamespace(user_id=user_id, run_id=run_uuid),
    )

    # Revision 1 exhaustion: emits once, dedupes repeat at same revision.
    _emit_repair_exhausted(invocation, task_id)
    _emit_repair_exhausted(invocation, task_id)

    # Revision 2 exhaustion on the same run_id: emits a second event for revision 2.
    with TestSessionLocal() as db:
        task = db.get(TaskRecord, task_id)
        assert task is not None
        task.current_revision = 2
        db.add(
            TaskPlanRecord(
                task_id=task_id,
                run_id=run_uuid,
                revision=2,
                digest=hashlib.sha256(b"rev2-plan").hexdigest(),
                status="validated",
                plan_json=plan_json,
            )
        )
        db.commit()

    _emit_repair_exhausted(invocation, task_id)
    _emit_repair_exhausted(invocation, task_id)

    with TestSessionLocal() as db:
        exhausted = (
            db.query(Event)
            .filter_by(conversation_id=conv_uuid, run_id=run_uuid, type="task.repair_exhausted")
            .order_by(Event.sequence)
            .all()
        )
    assert len(exhausted) == 2
    assert [_plan_revision_of(ev.payload) for ev in exhausted] == [1, 2]


def test_remaining_inference_budget_scopes_attempts_to_claim_fence():
    """Turn 1's ProviderAttempt rows do not exhaust Turn 2's inference budget."""
    from datetime import UTC, datetime, timedelta

    from src.openship.capabilities.contracts import decode_execution_config
    from src.openship.providers.contracts import RunLimits
    from src.openship.runs.models import RunJob
    from src.openship.runs.nodes.repair import remaining_inference_budget
    from src.openship.runs.queue import Claim
    from tests.test_task_decisions_v6 import _seed_v6_lane

    with TestSessionLocal() as db:
        task = _seed_v6_lane(db)
        run = db.get(Run, task.run_id)
        assert run is not None and run.execution_configuration is not None
        execution = decode_execution_config(run.execution_configuration)
        lease_until = datetime.now(UTC) + timedelta(minutes=5)
        run.status = "running"
        run.fence = 2
        db.add(
            RunJob(
                run_id=run.id,
                fence=2,
                owner_id="budget-worker",
                lease_until=lease_until,
            )
        )
        for ordinal in (1, 2):
            db.add(
                ProviderAttempt(
                    run_id=run.id,
                    ordinal=ordinal,
                    fence=1,
                    profile_id="fixture",
                    profile_revision="rev-1",
                    adapter="fixture",
                    requested_model="fixture-model",
                    outcome="succeeded",
                    reserved_output_tokens=16,
                )
            )
        db.commit()

        def _runtime(fence: int):
            return SimpleNamespace(
                session_factory=TestSessionLocal,
                claim=Claim(
                    run_id=run.id,
                    fence=fence,
                    lease_until=lease_until,
                    worker_id="budget-worker",
                    user_id=task.initiator_id,
                ),
                model_config=SimpleNamespace(
                    limits=RunLimits(max_attempts=2, max_output_tokens=1000)
                ),
                execution=execution,
            )

        assert remaining_inference_budget(db, _runtime(1), task.id) == "max_attempts"
        assert remaining_inference_budget(db, _runtime(2), task.id) is None
