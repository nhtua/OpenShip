"""SQLite v6 deliverable-continuity journey: one extending ``run_id`` over four turns.

Composes :mod:`tests.test_v6_single_run_continuity` (its entry builders and its
decision door) instead of reimplementing the harness. Proves the MVP invariants
on ONE ``run_id`` and ONE ``ConversationSession`` thread:

1a. Every turn extends the same run (``RunJob.dispatch_generation`` grows); no
    task successor is ever admitted, so exactly one :class:`TaskRecord` exists.
1b. Reasoning/planning stages stay invocable at any point (turn 4 re-plans the
    same task at plan revision 2 and carries the guard-named steps forward).
1c. All run-scoped message/step/artifact context stays visible on that run.
1d. Sandbox profiles carry bidirectional I/O, including text/csv and image/png.

.. warning::
    The repair leg is pinned on environment-independent durable facts (the
    failed attempt's ``exit_code``, the repair re-dispatch, the final attempt's
    committed outputs). The outcome vocabulary ``python_exception`` is
    redaction-dependent: this worktree's ``.git`` file points at a nonexistent
    path, so ``rayloc redact`` returns rc=2 for every payload,
    ``diagnostics_available`` is False and reports.py classifies the leg as
    ``process_failed``. Only a healthy ``.git`` tree turns that name green.
"""

from __future__ import annotations

import json
import uuid

from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.execution.models import ToolOperation
from src.openship.runs.models import Event, ProviderAttempt, Run, RunJob
from src.openship.runs.sessions.models import ConversationSession, SessionStageRecord
from src.openship.runs.sessions.stages import load_stage_input
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_contracts import read_canonical_plan
from src.openship.runs.tasks.v6_projections import project_task_summary_v2
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney
from tests.fixtures.planning_v2.stages import CHART_BYTES
from tests.test_v6_single_run_continuity import (
    _interpret_entry,
    _submit_open_decision,
    _text_entry,
)

_WAGES_CSV = "city,wage\nAustin,100\nBoston,120\n"


def _stage_input_receipts(db, *, session_id, exclude_keys: frozenset = frozenset()) -> list:
    """The committed stage-input receipts this session's ledger holds beyond ``exclude_keys``.

    Durable rows only: each :class:`SessionStageRecord` whose payload is an input
    receipt is re-read through the maintained loader, so the catalog it names is
    the admission the stage actually showed the model - a later stage reusing an
    earlier turn's committed artifact is provable here, not from client bookkeeping.
    """
    receipts = []
    for row in db.query(SessionStageRecord).filter_by(session_id=session_id).all():
        if row.stage_key in exclude_keys:
            continue
        try:
            receipt = load_stage_input(db, ref=row.stage_key)
        except ValueError:
            continue
        if receipt is not None:
            receipts.append(receipt)
    return receipts


# The step that reads the upload and republishes it as the text/csv deliverable.
_READ_WAGES_PROGRAM = (
    "import csv, os\n"
    "from pathlib import Path\n"
    "src = Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages-raw.csv'\n"
    "rows = list(csv.DictReader(src.read_text(encoding='utf-8').splitlines()))\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'wages.csv'\n"
    "out.write_text('city,wage\\n' + '\\n'.join(\n"
    "    f\"{r['city']},{r['salary']}\" for r in rows\n"
    ") + '\\n', encoding='utf-8')\n"
)
# The self-repair correction: the header this conversation carries is 'wage'.
_READ_WAGES_FIXED = _READ_WAGES_PROGRAM.replace("r['salary']", "r['wage']")
_ANALYZE_PROGRAM = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "rows = list(csv.DictReader((Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages-raw.csv')"
    ".read_text(encoding='utf-8').splitlines()))\n"
    "values = [int(row['wage']) for row in rows]\n"
    "Path(os.environ['OPENSHIP_OUTPUT_DIR']).mkdir(parents=True, exist_ok=True)\n"
    "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'averages.json').write_text(\n"
    "    json.dumps({'avg_wage': sum(values) / len(values)}), encoding='utf-8'\n"
    ")\n"
)
# The revision-2 leg transforms the retained rev-1 CSV into a real PNG.
_CHART_PROGRAM = (
    "import csv, os\n"
    "from pathlib import Path\n"
    "rows = list(csv.DictReader((Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv')"
    ".read_text(encoding='utf-8').splitlines()))\n"
    "assert len(rows) == 2\n"
    "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'chart.png').write_bytes("
    f"{CHART_BYTES!r}\n"
    ")\n"
)


def _plan_entry(steps: list[dict]) -> dict:
    v3_steps = [
        step if "milestone_id" in step else {**step, "milestone_id": "m1"}
        for step in steps
    ]
    return {
        "expects": {"contains": ["Stage: draft the executable plan for the admitted turn"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "plan": {
                            "goal": "Publish wages.csv, averages.json and chart.png for this conversation",
                            "summary": "Read the wage table, average it, then chart the retained table.",
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": "Publish deliverables", "phase": "act", "status": "active"}
                            ],
                            "steps": v3_steps,
                        }
                    }
                )
            ],
            "finish_reason": "stop",
            "usage": [400, 150, 550],
        },
    }


def _read_step(profile_id: str) -> dict:
    return {
        "id": "read",
        "title": "Read the wage table into the CSV deliverable",
        "capability": "python_execute",
        "profile_id": profile_id,
        "input_names": ["wages-raw.csv"],
        "output_aliases": ["wages.csv"],
        "reviewed_checks": [],
    }


def _analyze_step() -> dict:
    return {
        "id": "analyze",
        "title": "Average the wage table into averages.json",
        "capability": "python_execute",
        "profile_id": "logs-data",
        "input_names": ["wages-raw.csv"],
        "output_aliases": ["averages.json"],
        "reviewed_checks": [],
    }


def _chart_step() -> dict:
    return {
        "id": "chart",
        "title": "Chart the retained wage table into chart.png",
        "capability": "python_execute",
        "profile_id": "devops-shell",
        "dependencies": ["read", "analyze"],
        "input_names": ["wages.csv"],
        "output_aliases": ["chart.png"],
        "reviewed_checks": [],
    }


def _tool_entry(
    step_id: str,
    source: str,
    *,
    profile_id: str,
    output_media: dict,
    input_ids: dict | None = None,
) -> dict:
    return {
        "expects": {
            "contains": [f"Stage: carry out plan step {step_id}"],
            "tools_include": ["python_execute"],
        },
        "answer": {
            "tool_call": {
                "name": "python_execute",
                "arguments": {
                    "profile_id": profile_id,
                    "source": source,
                    "input_ids": input_ids if input_ids is not None else {"wages.csv": "@upload:0"},
                    "output_media": output_media,
                },
            },
            "finish_reason": "tool_calls",
        },
    }


def _diagnosis_entry() -> dict:
    return {
        "expects": {"contains": ["Stage: diagnose settled failure"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "diagnosis": "KeyError on column 'salary'; the admitted header is 'wage'",
                        "corrected_approach": "Read r['wage'] instead of r['salary']",
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }


def _assess_entry(action: str, reason: str) -> dict:
    return {
        "expects": {"contains": ["Stage: assess next step outcome"]},
        "answer": {
            "parts": [json.dumps({"assessment": {"action": action, "reason": reason}})],
            "finish_reason": "stop",
        },
    }


_CONTINUITY_SCRIPT = (
    # Turn 1: discussion, no plan.
    _interpret_entry("informational", "Conversational question about the wage table."),
    _text_entry("Discuss the wage table", "Turn 1: the wage table has two cities."),
    # Turn 2: task -> plan approval -> failing leg -> self-repair -> deliverables.
    _interpret_entry("task", "Publish wages.csv and averages.json from the wage table."),
    _plan_entry([_read_step("logs-data"), _analyze_step()]),
    _tool_entry("read", _READ_WAGES_PROGRAM, profile_id="logs-data", output_media={"wages.csv": "text/csv"}, input_ids={"wages-raw.csv": "@upload:0"}),
    _diagnosis_entry(),
    _tool_entry("read", _READ_WAGES_FIXED, profile_id="logs-data", output_media={"wages.csv": "text/csv"}, input_ids={"wages-raw.csv": "@upload:0"}),
    _assess_entry("continue", "The CSV deliverable is committed; average it next."),
    _tool_entry(
        "analyze",
        _ANALYZE_PROGRAM,
        profile_id="logs-data",
        output_media={"averages.json": "application/json"},
        input_ids={"wages-raw.csv": "@upload:0"},
    ),
    _assess_entry("synthesize_answer", "Both rev-1 deliverables are committed; answer now."),
    _text_entry("Stage: synthesize final verified answer", "Turn 2: wages.csv and averages.json are ready."),
    # Turn 3: follow-up Q&A that reads turn 2's committed CSV.
    _interpret_entry("informational", "Follow-up answered from the committed CSV."),
    _text_entry("Stage:", "Turn 3: the mean wage is 110.0."),
    # Turn 4: re-plan at revision 2, another sandbox profile, PNG deliverable.
    _interpret_entry("task", "Chart the retained wage table into chart.png."),
    _plan_entry([_read_step("logs-data"), _analyze_step(), _chart_step()]),
    _tool_entry(
        "chart",
        _CHART_PROGRAM,
        profile_id="devops-shell",
        output_media={"chart.png": "image/png"},
        input_ids={"wages.csv": "@upload:1"},
    ),
    _assess_entry("synthesize_answer", "The PNG deliverable is committed; answer now."),
    _text_entry("Stage: synthesize final verified answer", "Turn 4: chart.png is ready."),
)


def test_one_run_extends_across_four_turns_and_publishes_its_deliverables(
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
    conversation_id = journey.create_conversation(title="Deliverable continuity")
    wages_id = journey.upload_csv("wages-raw.csv", _WAGES_CSV)

    # T1: discussion on a fresh run, no plan.
    run_id = journey.submit_turn("Discuss the wage table")
    assert journey.drain() == [True]

    # T2: the same run extends; copilot approves the plan, then self-repair redoes the leg.
    assert journey.submit_turn("Publish wages.csv and averages.json", artifact_ids=[wages_id]) == run_id
    assert journey.drain() == [True]
    confirm = _submit_open_decision(
        client,
        authorized_client,
        conversation_id=conversation_id,
        run_id=run_id,
        expected_kind="plan_confirmation",
        action="confirm",
    )
    assert confirm["resuming_run_id"] == run_id
    assert journey.drain() == [True]

    # T3: a follow-up that names turn 2's committed CSV instead of re-uploading it.
    with TestSessionLocal() as db:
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
    csv_id = csv_rows[0]
    assert str(csv_id.id) != wages_id
    assert journey.attach_artifact(str(csv_id.id)) == 1
    assert journey.submit_turn("What is the mean wage?", artifact_ids=[str(csv_id.id)]) == run_id
    assert journey.drain() == [True]

    # 1c: turn 3's stage requests really carried the committed CSV's identity - read
    # from the durable ledger rows, so the model was shown it, not just the client.
    with TestSessionLocal() as db:
        t3_receipts = _stage_input_receipts(
            db, session_id=session_row.id, exclude_keys=stage_keys_before_t3
        )
    assert t3_receipts, "turn 3 committed no stage-input receipt"
    t3_refs = {str(ref.id): ref.sha256 for receipt in t3_receipts for ref in receipt.catalog.artifact_refs}
    assert str(csv_id.id) in t3_refs, f"turn 3 catalog refs: {sorted(t3_refs)}"
    assert t3_refs[str(csv_id.id)] == csv_id.sha256, (
        f"turn 3 named a different wages.csv identity: {t3_refs[str(csv_id.id)]} != {csv_id.sha256}"
    )

    # T4: re-plan of the SAME task at revision 2, under another sandbox profile.
    assert journey.submit_turn("Chart the retained wage table", artifact_ids=[str(csv_id.id)]) == run_id
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        run_now = db.get(Run, uuid.UUID(run_id))
        trace = [
            e.type
            for e in db.query(Event)
            .filter_by(run_id=uuid.UUID(run_id))
            .order_by(Event.sequence)
            .all()
        ][-14:]
    assert run_now.error_code is None, f"tail={trace}, consumed={journey.script_consumed}"
    revise = _submit_open_decision(
        client,
        authorized_client,
        conversation_id=conversation_id,
        run_id=run_id,
        expected_kind="plan_confirmation",
        action="confirm",
    )
    assert revise["resuming_run_id"] == run_id
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        runs = db.query(Run).filter_by(conversation_id=uuid.UUID(conversation_id)).all()
        sessions = (
            db.query(ConversationSession).filter_by(conversation_id=uuid.UUID(conversation_id)).all()
        )
        jobs = db.query(RunJob).filter_by(run_id=uuid.UUID(run_id)).all()
        tasks = db.query(TaskRecord).filter_by(conversation_id=uuid.UUID(conversation_id)).all()
        decisions = (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=uuid.UUID(run_id), schema_version=2)
            .order_by(TaskDecisionRecord.created_at)
            .all()
        )
        attempts = (
            db.query(ProviderAttempt).filter_by(run_id=uuid.UUID(run_id)).order_by(ProviderAttempt.ordinal).all()
        )
        messages = (
            db.query(Message)
            .filter_by(conversation_id=uuid.UUID(conversation_id), role="assistant")
            .order_by(Message.created_at)
            .all()
        )
        published = {
            a.display_name: a
            for a in db.query(Artifact)
            .filter_by(
                conversation_id=uuid.UUID(conversation_id),
                kind="analysis_output",
                status="ready",
            )
            .all()
        }
        plan_rows = (
            db.query(TaskPlanRecord).filter_by(run_id=uuid.UUID(run_id)).order_by(TaskPlanRecord.revision).all()
        )
        stage_rows = (
            db.query(SessionStageRecord)
            .filter_by(session_id=uuid.UUID(str(sessions[0].id)))
            .order_by(SessionStageRecord.created_at)
            .all()
        )

    assert len(runs) == 1 and len(sessions) == 1
    assert str(runs[0].id) == run_id
    assert runs[0].status == "completed"
    assert runs[0].graph_thread_id == str(sessions[0].id)
    assert sessions[0].status == "idle"
    assert set(journey.threads) == {str(sessions[0].id)}

    # 1a: the run extended in place; no successor run and no successor task.
    assert len(jobs) == 1
    assert jobs[0].dispatch_generation > 1
    assert len(tasks) == 1
    task = tasks[0]
    assert task.status == "completed"
    assert task.current_revision == 2

    summary = project_task_summary_v2(TestSessionLocal(), task_id=task.id)
    assert summary is not None
    assert str(summary.origin_run_id) == run_id
    assert str(summary.current_run_id) == run_id
    assert summary.plan_revision == 2

    # 1b: the revision-2 plan carried the guard-named steps forward.
    assert [row.revision for row in plan_rows] == [1, 2]
    rev1 = read_canonical_plan(plan_rows[0])
    rev2 = read_canonical_plan(plan_rows[1])
    assert rev1 is not None and rev2 is not None
    assert [step.id for step in rev1.steps] == ["read", "analyze"]
    assert {"read", "analyze"} <= {step.id for step in rev2.steps}
    assert [step.id for step in rev2.steps] == ["read", "analyze", "chart"]
    # 1b: the session's stage records stayed addressable for both plan drafts.
    assert stage_rows
    assert len({row.stage_key for row in stage_rows}) >= 2

    # 1d: two different sandbox profiles served the two turns, both bidirectional.
    assert [(s.id, s.profile_id) for s in rev1.steps] == [("read", "logs-data"), ("analyze", "logs-data")]
    assert [s.profile_id for s in rev2.steps if s.id == "chart"] == ["devops-shell"]
    assert published["wages.csv"].status == "ready"
    assert published["wages.csv"].media_type == "text/csv"
    assert published["averages.json"].status == "ready"
    assert published["averages.json"].media_type == "application/json"
    assert published["chart.png"].status == "ready"
    assert published["chart.png"].media_type == "image/png"

    # 1c: the run-scoped message/step/artifact context stayed visible throughout.
    assert len(messages) == 4
    assert len({m.id for m in messages}) == 4
    assert all(str(m.run_id) == run_id for m in messages)
    assert [a.ordinal for a in attempts] == list(range(1, len(attempts) + 1))
    assert len({a.fence for a in attempts}) >= 4
    assert [d.kind for d in decisions] == ["plan_confirmation", "plan_confirmation"]
    assert [d.plan_revision for d in decisions] == [1, 2]
    assert summary.report_links == ()

    with TestSessionLocal() as db:
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(ToolOperation.created_at)
            .all()
        )
        step_attempts = (
            db.query(TaskStepAttempt)
            .filter_by(task_id=task.id)
            .order_by(TaskStepAttempt.ordinal)
            .all()
        )
        events = (
            db.query(Event)
            .filter_by(run_id=uuid.UUID(run_id))
            .order_by(Event.sequence)
            .all()
        )

    assert [op.status for op in operations] == ["failed", "succeeded", "succeeded", "succeeded"]
    failed_leg = json.loads(operations[0].result_json)
    assert failed_leg["exit_code"] == 1, f"failed leg envelope: {sorted(failed_leg)}"
    assert failed_leg["completion_observed"] is True
    assert json.loads(operations[1].result_json)["exit_code"] == 0
    assert sorted((a.plan_revision, a.step_id, a.status) for a in step_attempts) == [
        (1, "analyze", "succeeded"),
        (1, "read", "failed"),
        (1, "read", "succeeded"),
        (2, "chart", "succeeded"),
    ], f"step attempts: {[(a.plan_revision, a.step_id, a.status) for a in step_attempts]}"
    assert len([a for a in step_attempts if a.step_id == "read"]) == 2
    assert sum(1 for e in events if e.type == "task.plan_proposed") == 2
    task_events = [e.type for e in events if e.type.startswith("task.")]
    assert task_events.count("task.attempt_recorded") == 3
    assert task_events.count("task.verification_recorded") == 3
    assert journey.script_consumed == len(_CONTINUITY_SCRIPT)
    assert journey.live_factory_calls == []
