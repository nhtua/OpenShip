"""Anytime reasoning & planning acceptance suite for v6 native continuity."""

from __future__ import annotations

import json
import uuid

from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.runs.models import Event, Run
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

_CSV_READ = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "rows = list(csv.DictReader((Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv')"
    ".read_text(encoding='utf-8').splitlines()))\n"
    "values = [int(row['wage']) for row in rows]\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
)

_TURN2_STATS_SOURCE = (
    _CSV_READ + "(out / 'turn2_stats.json').write_text("
    "json.dumps({'count': len(values), 'total_wage': sum(values), 'marker': 'T2_OK'}), encoding='utf-8')\n"
)

_EXPLORE_SOURCE = (
    _CSV_READ + "(out / 'explore_stats.json').write_text("
    "json.dumps({'count': len(values), 'total_wage': sum(values), 'marker': 'EXPLORE_OK'}), encoding='utf-8')\n"
)

_REPORT_SOURCE = (
    _CSV_READ + "(out / 'final_report.json').write_text("
    "json.dumps({'avg_wage': sum(values) / len(values), 'source': 'REVISED'}), encoding='utf-8')\n"
)

_TURN5_SOURCE = (
    _CSV_READ + "(out / 'turn5_result.json').write_text("
    "json.dumps({'turn5_marker': 'T5_OK', 'count': len(values)}), encoding='utf-8')\n"
)


def _fenced_interpret_entry(classification: str, explanation: str) -> dict:
    """Interpret entry wrapped in a ```json fenced envelope to test _envelope() unwrapping."""
    return {
        "expects": {"contains": ["Stage: interpret the admitted conversation turn"]},
        "answer": {
            "parts": [
                "```json\n"
                + json.dumps(
                    {
                        "assessment": {
                            "classification": classification,
                            "explanation": explanation,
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
                + "\n```"
            ],
            "finish_reason": "stop",
            "usage": [200, 30, 230],
        },
    }


def _interpret_entry(classification: str, explanation: str) -> dict:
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
            "usage": [200, 30, 230],
        },
    }


def _plan_entry(goal: str, steps: list[dict]) -> dict:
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
                            "goal": goal,
                            "summary": goal,
                            "constraints": [],
                            "milestones": [
                                {"id": "m1", "title": goal, "phase": "act", "status": "active"}
                            ],
                            "steps": v3_steps,
                        }
                    }
                )
            ],
            "finish_reason": "stop",
            "usage": [300, 100, 400],
        },
    }


def _tool_entry(name: str, arguments: dict) -> dict:
    return {
        "expects": {"tools_include": [name]},
        "answer": {
            "tool_call": {"name": name, "arguments": arguments},
            "finish_reason": "tool_calls",
        },
    }


def _python_step_entry(
    source: str, input_ids: dict[str, str], output_media: dict[str, str]
) -> dict:
    return _tool_entry(
        "python_execute",
        {"source": source, "input_ids": input_ids, "output_media": output_media},
    )


def _text_entry(contains: str, reply: str) -> dict:
    return {
        "expects": {"contains": [contains]},
        "answer": {"parts": [reply], "finish_reason": "stop", "usage": [200, 20, 220]},
    }


def _assess_entry(action: str, reason: str) -> dict:
    return {
        "expects": {"contains": ["Stage: assess next step outcome."]},
        "answer": {
            "parts": [json.dumps({"action": action, "reason": reason})],
            "finish_reason": "stop",
            "usage": [200, 30, 230],
        },
    }


def _confirm_open_plan_if_waiting(
    client, authorized_client, journey: NativeJourney, conversation_id: str, run_id: str
) -> None:
    with TestSessionLocal() as db:
        req = (
            db.query(TaskDecisionRecord)
            .filter_by(
                run_id=uuid.UUID(run_id),
                state="open",
                schema_version=2,
                kind="plan_confirmation",
            )
            .one_or_none()
        )
        if req is None:
            return
        session = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .one()
        )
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
            "action": "confirm",
        }
        task_id = req.task_id
    resp = client.post(f"/api/tasks/{task_id}/decisions", json=payload, headers=authorized_client)
    assert resp.status_code == 200, resp.text
    assert journey.drain() == [True]


def test_five_turn_anytime_reasoning_and_replanning_on_single_run(
    client, authorized_client, monkeypatch, tmp_path
):
    """Five auto-mode turns on one run_id: fenced envelopes, empty reviewed_checks,
    post-verify synthesize_answer, revise with preserved verified steps, and a
    fresh task with distinct step IDs."""
    script = (
        # --- Turn 1: informational with ```json fenced interpret envelope ---
        _fenced_interpret_entry("informational", "Acknowledge the greeting."),
        _text_entry(
            "Turn 1 greeting",
            "Hello! I can help with data analysis tasks.",
        ),
        # --- Turn 2: task rev 1, reviewed_checks=[] -> exit-0 + validate_outputs -> assess_next synthesize_answer ---
        _interpret_entry("task", "Compute turn2 stats with no explicit criteria."),
        _plan_entry(
            "Compute turn2 stats",
            [
                {
                    "id": "explore_step",
                    "title": "Compute turn2 stats",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["turn2_stats.json"],
                    "reviewed_checks": [],
                },
            ],
        ),
        _python_step_entry(
            _TURN2_STATS_SOURCE,
            {"wages.csv": "@upload:0"},
            {"turn2_stats.json": "application/json"},
        ),
        _assess_entry("synthesize_answer", "Turn 2 stats verified, synthesize answer."),
        _text_entry(
            "Stage: synthesize final verified answer",
            "Turn 2 stats ready.",
        ),
        # --- Turn 3: informational follow-up -> natural answer, no 'Basis:' ---
        _interpret_entry("informational", "Acknowledge Turn 2 stats."),
        _text_entry("Turn 3 note", "Noted. The stats look correct."),
        # --- Turn 4: task rev 2 [explore_step, report_step] -> explore verifies -> assess_next revise -> rev 3 updates report_step, preserves explore_step -> auto-executes report_step ---
        _interpret_entry("task", "Explore then report with a revision mid-task."),
        _plan_entry(
            "Explore then report",
            [
                {
                    "id": "explore_step",
                    "title": "Explore stats",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["explore_stats.json"],
                    "reviewed_checks": [],
                },
                {
                    "id": "report_step",
                    "title": "Report step",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["final_report.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "report-step-shape",
                            "kind": "json_shape",
                            "required": True,
                            "output_alias": "final_report.json",
                            "required_keys": ["avg_wage", "source"],
                        }
                    ],
                },
            ],
        ),
        _python_step_entry(
            _EXPLORE_SOURCE,
            {"wages.csv": "@upload:0"},
            {"explore_stats.json": "application/json"},
        ),
        _assess_entry("revise", "Revise plan from explore_step observations."),
        _plan_entry(
            "Explore then report",
            [
                {
                    "id": "explore_step",
                    "title": "Explore stats",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["explore_stats.json"],
                    "reviewed_checks": [],
                },
                {
                    "id": "report_step",
                    "title": "Revised report step",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["final_report.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "report-step-shape",
                            "kind": "json_shape",
                            "required": True,
                            "output_alias": "final_report.json",
                            "required_keys": ["avg_wage", "source"],
                        }
                    ],
                },
            ],
        ),
        _python_step_entry(
            _REPORT_SOURCE,
            {"wages.csv": "@upload:0"},
            {"final_report.json": "application/json"},
        ),
        _text_entry(
            "Stage: synthesize final verified answer",
            "Turn 4 report ready.",
        ),
        # --- Turn 5: task rev 4 new task plan with distinct step IDs, no recovery_history_conflict or plan_gate ---
        _interpret_entry("task", "New task with distinct step IDs on Turn 5."),
        _plan_entry(
            "Turn 5 fresh task",
            [
                {
                    "id": "t5_explore",
                    "title": "Turn 5 explore",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["turn5_result.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "t5-result-shape",
                            "kind": "json_shape",
                            "required": True,
                            "output_alias": "turn5_result.json",
                            "required_keys": ["turn5_marker", "count"],
                        }
                    ],
                },
            ],
        ),
        _python_step_entry(
            _TURN5_SOURCE,
            {"wages.csv": "@upload:0"},
            {"turn5_result.json": "application/json"},
        ),
        _text_entry(
            "Stage: synthesize final verified answer",
            "Turn 5 done.",
        ),
    )
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: script,
    )
    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ordinary-two-turns",
        tools=True,
        profile_limits={"max_output_tokens": 500, "max_attempts": 24},
    )
    journey.enable_sandbox()
    journey.set_agent_mode("auto", expected_revision=1)
    conversation_id = journey.create_conversation(title="Five-turn anytime reasoning")
    wages_id = journey.upload_csv("wages.csv", "city,wage\nAustin,100\nBoston,120\n")

    # Turn 1 (informational, fenced envelope)
    run_id = journey.submit_turn("Turn 1 greeting", artifact_ids=[wages_id])
    assert journey.drain() == [True]
    # Turn 2 (task rev 1, reviewed_checks=[], synthesize_answer)
    assert journey.submit_turn("Turn 2 compute stats", artifact_ids=()) == run_id
    assert journey.drain() == [True]
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conversation_id, run_id)
    # Turn 3 (informational follow-up)
    assert journey.submit_turn("Turn 3 note", artifact_ids=()) == run_id
    assert journey.drain() == [True]
    # Turn 4 (task rev 2 -> revise -> rev 3 -> report_step)
    assert journey.submit_turn("Turn 4 explore then revise report", artifact_ids=()) == run_id
    assert journey.drain() == [True]
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conversation_id, run_id)
    # Turn 4's verdict ledger, read before Turn 5's fresh plan replaces it: the
    # revise carried explore_step's durable verdict forward, it did not merely
    # skip re-executing it.
    with TestSessionLocal() as db:
        rev3_rows = db.query(TaskRecord).filter_by(run_id=uuid.UUID(run_id)).all()
    assert "explore_step" in json.loads(rev3_rows[0].verified_steps_json), (
        "Turn 4's revise kept explore_step's verdict on the evolving row"
    )
    # Turn 5 (task rev 4, distinct step IDs)
    assert journey.submit_turn("Turn 5 fresh task", artifact_ids=()) == run_id
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=uuid.UUID(run_id), kind="plan_confirmation", state="open")
            .count()
            == 0
        ), (
            "Turn 5's fresh plan parked no plan_gate stop: the auto-mode gate is "
            "asserted here, never silently confirmed after the fact"
        )
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conversation_id, run_id)

    # Verify final state: run completed, artifacts produced, verdicts preserved
    with TestSessionLocal() as db:
        run_obj = db.get(Run, uuid.UUID(run_id))
        assert run_obj is not None and run_obj.status == "completed"

        turn2_art = (
            db.query(Artifact)
            .filter_by(
                conversation_id=uuid.UUID(conversation_id), display_name="turn2_stats.json"
            )
            .one()
        )
        report_art = (
            db.query(Artifact)
            .filter_by(
                conversation_id=uuid.UUID(conversation_id), display_name="final_report.json"
            )
            .one()
        )
        t5_art = (
            db.query(Artifact)
            .filter_by(
                conversation_id=uuid.UUID(conversation_id), display_name="turn5_result.json"
            )
            .one()
        )
        turn2_payload = json.loads(
            (journey.storage_root / turn2_art.relative_storage_key).read_bytes().decode()
        )
        report_payload = json.loads(
            (journey.storage_root / report_art.relative_storage_key).read_bytes().decode()
        )
        t5_payload = json.loads(
            (journey.storage_root / t5_art.relative_storage_key).read_bytes().decode()
        )
        _task_rows = db.query(TaskRecord).filter_by(run_id=uuid.UUID(run_id)).all()

    assert turn2_payload == {"count": 2, "total_wage": 220, "marker": "T2_OK"}
    assert report_payload == {"avg_wage": 110.0, "source": "REVISED"}
    assert t5_payload == {"turn5_marker": "T5_OK", "count": 2}

    # Turn 1 & Turn 3 answers are natural prose: no 'Basis:' policing survived
    with TestSessionLocal() as db:
        replies = (
            db.query(Message)
            .filter_by(conversation_id=uuid.UUID(conversation_id))
            .order_by(Message.created_at)
            .all()
        )
        attempts = db.query(TaskStepAttempt).filter_by(run_id=uuid.UUID(run_id)).all()
        plans = db.query(TaskPlanRecord).filter_by(run_id=uuid.UUID(run_id)).all()
    prose = [str(m.content or "") for m in replies if m.role == "assistant"]
    assert "Hello! I can help with data analysis tasks." in prose
    assert "Noted. The stats look correct." in prose
    assert all("Basis:" not in text for text in prose)

    # Turn 4's revise kept explore_step's verdict: rev 1 and rev 2 each ran it
    # once, rev 3 re-executed only report_step, and the task climbed to rev 4.
    assert (
        sum(
            1
            for msgs in journey.transport.observed_messages
            if msgs
            and "carry out plan step explore_step (Explore stats)"
            in str(msgs[-1].get("content") or "")
        )
        == 1
    )
    assert sorted(att.plan_revision for att in attempts if att.step_id == "explore_step") == [1, 2]
    assert [att.plan_revision for att in attempts if att.step_id == "report_step"] == [3]
    assert sorted(plan.revision for plan in plans) == [1, 2, 3, 4]

    # Turn 5's fresh plan answers from its own verified step: no stop stop-word.
    assert prose[-1] == "Turn 5 done."
    assert all("dispatch completion is uncertain" not in text for text in prose)


def _find_observed_messages(journey: NativeJourney, needle: str) -> tuple[dict, ...]:
    for msgs in journey.transport.observed_messages:
        if msgs and needle in str(msgs[-1].get("content") or ""):
            return msgs
    raise AssertionError(f"no observed request with last message containing {needle!r}")


def test_post_verify_assess_next_actions_and_natural_reviewed_checks(
    client, authorized_client, monkeypatch, tmp_path
):
    """Tests post-verify continue, repair (3 attempts -> repair_exhausted),
    needs_input wait, and explicit numeric_value reviewed_checks without
    'under key X' or 25% goal overlap."""
    script = (
        # --- Turn 1: post-verify continue across steps ---
        _interpret_entry("task", "Two steps with post-verify continue."),
        _plan_entry(
            "Two step pipeline",
            [
                {
                    "id": "step_a",
                    "title": "Step A",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["step_a.json"],
                    "reviewed_checks": [],
                },
                {
                    "id": "step_b",
                    "title": "Step B",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["step_b.json"],
                    "reviewed_checks": [],
                },
            ],
        ),
        # Step A executes
        _python_step_entry(
            "import json, os\nfrom pathlib import Path\nout = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n(out / 'step_a.json').write_text(json.dumps({'a': 1}), encoding='utf-8')\n",
            {"wages.csv": "@upload:0"},
            {"step_a.json": "application/json"},
        ),
        # Post-verify assess_next: continue to step_b
        _assess_entry("continue", "Step A verified, continue to step B."),
        # Step B executes
        _python_step_entry(
            "import json, os\nfrom pathlib import Path\nout = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n(out / 'step_b.json').write_text(json.dumps({'b': 2}), encoding='utf-8')\n",
            {"wages.csv": "@upload:0"},
            {"step_b.json": "application/json"},
        ),
        # Post-verify assess_next: finish
        _assess_entry("finish", "All verified."),
        _text_entry("Stage: synthesize final verified answer", "Two-step pipeline done."),
        # --- Turn 2: post-verify repair (up to 3 total attempts then repair_exhausted) ---
        _interpret_entry("task", "Repair loop test."),
        _plan_entry(
            "Repair loop",
            [
                {
                    "id": "repair_step",
                    "title": "Step to repair",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["repair_out.json"],
                    "reviewed_checks": [],
                },
            ],
        ),
        # Attempt 1
        _python_step_entry(
            "import json, os\nfrom pathlib import Path\nout = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n(out / 'repair_out.json').write_text(json.dumps({'attempt': 1}), encoding='utf-8')\n",
            {"wages.csv": "@upload:0"},
            {"repair_out.json": "application/json"},
        ),
        _assess_entry("repair", "Output did not hold up."),
        # Attempt 2
        _python_step_entry(
            "import json, os\nfrom pathlib import Path\nout = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n(out / 'repair_out.json').write_text(json.dumps({'attempt': 2}), encoding='utf-8')\n",
            {"wages.csv": "@upload:0"},
            {"repair_out.json": "application/json"},
        ),
        _assess_entry("repair", "Still not holding up."),
        # Attempt 3 (max_repairs_per_step=2, so 1+2=3 total -> exhausted)
        _python_step_entry(
            "import json, os\nfrom pathlib import Path\nout = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n(out / 'repair_out.json').write_text(json.dumps({'attempt': 3}), encoding='utf-8')\n",
            {"wages.csv": "@upload:0"},
            {"repair_out.json": "application/json"},
        ),
        _assess_entry("repair", "Exhausted."),
        # --- Turn 3: explicit numeric_value reviewed_checks without 'under key X' ---
        _interpret_entry("task", "Numeric reviewed checks test."),
        _plan_entry(
            "Numeric checks",
            [
                {
                    "id": "numeric_step",
                    "title": "Numeric value check",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["numeric_out.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "numeric-check",
                            "kind": "numeric_value",
                            "required": True,
                            "csv_input": "wages.csv",
                            "csv_column": "wage",
                            "csv_operation": "mean",
                            "json_path": ["value"],
                            "output_alias": "numeric_out.json",
                        }
                    ],
                },
            ],
        ),
        _python_step_entry(
            "import json, os\nfrom pathlib import Path\nout = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n(out / 'numeric_out.json').write_text(json.dumps({'value': 110.0}), encoding='utf-8')\n",
            {"wages.csv": "@upload:0"},
            {"numeric_out.json": "application/json"},
        ),
        # numeric_step declares reviewed_checks, so its verified verdict routes
        # deterministically to synthesis: no extra assess_next turn is paid.
        _text_entry("Stage: synthesize final verified answer", "Numeric checks verified."),
        # --- Turn 4: needs_input wait parks the run as the final turn ---
        _interpret_entry("task", "Needs input test."),
        _plan_entry(
            "Needs input",
            [
                {
                    "id": "needs_step",
                    "title": "Step needing input",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["needs_out.json"],
                    "reviewed_checks": [],
                },
            ],
        ),
        _python_step_entry(
            "import json, os\nfrom pathlib import Path\nout = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n(out / 'needs_out.json').write_text(json.dumps({'partial': True}), encoding='utf-8')\n",
            {"wages.csv": "@upload:0"},
            {"needs_out.json": "application/json"},
        ),
        _assess_entry("needs_input", "Missing information to proceed."),
    )
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: script,
    )
    journey = NativeJourney(
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        scenario="ordinary-two-turns",
        tools=True,
        profile_limits={"max_output_tokens": 500, "max_attempts": 24},
    )
    journey.enable_sandbox()
    journey.set_agent_mode("auto", expected_revision=1)
    conversation_id = journey.create_conversation(title="Post-verify assess_next actions")
    wages_id = journey.upload_csv("wages.csv", "city,wage\nAustin,100\nBoston,120\n")

    # Turn 1: post-verify continue
    run_id = journey.submit_turn("Turn 1 two step pipeline", artifact_ids=[wages_id])
    assert journey.drain() == [True]
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conversation_id, run_id)

    # Turn 2: post-verify repair settles with repair_exhausted after 3 attempts
    assert journey.submit_turn("Turn 2 repair loop", artifact_ids=()) == run_id
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        t2_attempts = [
            row
            for row in db.query(TaskStepAttempt).filter_by(run_id=uuid.UUID(run_id)).all()
            if row.step_id == "repair_step"
        ]
        assert [row.ordinal for row in t2_attempts] == [1, 2, 3], (
            f"the repair loop charged {len(t2_attempts)} attempts, not 3"
        )
        assert (
            db.query(Event)
            .filter(
                Event.run_id == uuid.UUID(run_id),
                Event.type == "task.repair_exhausted",
            )
            .count()
            == 1
        ), "the exhausted repair cycle minted no task.repair_exhausted moment"
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=uuid.UUID(run_id), kind="clarification", state="open")
            .count()
            == 0
        ), "the exhausted repair cycle left an open wait Turn 3 could not promote"
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conversation_id, run_id)

    # Turn 3: the numeric reviewed_checks turn promotes cleanly after the
    # settled repair loop and verifies its numeric_value check. The admitted
    # request has to name the numeric question the reviewed check answers - its
    # operation, the column it governs, the output file and the explicit answer
    # key - because the plan contract refuses to let the stage pick a question
    # the person never approved (runs/tasks/inference.py::_request_binding).
    assert journey.submit_turn(
        "Turn 3 numeric checks: compute the mean wage under key value into numeric_out.json",
        artifact_ids=(),
    ) == run_id
    assert journey.drain() == [True]
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conversation_id, run_id)

    # Turn 4: needs_input parks an open clarification the run waits on, so the
    # episode ends on the wait rather than promoting another turn past it.
    assert journey.submit_turn("Turn 4 needs input", artifact_ids=()) == run_id
    assert journey.drain() == [True]
    with TestSessionLocal() as db:
        assert (
            db.get(Run, uuid.UUID(run_id)).status == "waiting_input"
        ), "needs_input left the run in a state that waits on nothing"
        assert (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=uuid.UUID(run_id), kind="clarification", state="open")
            .count()
            == 1
        ), "needs_input parked no open clarification the person can answer"
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conversation_id, run_id)

    # Verify artifacts and run state
    with TestSessionLocal() as db:
        run_obj = db.get(Run, uuid.UUID(run_id))
        assert run_obj is not None

        step_b_art = (
            db.query(Artifact)
            .filter_by(conversation_id=uuid.UUID(conversation_id), display_name="step_b.json")
            .one()
        )
        step_b_payload = json.loads(
            (journey.storage_root / step_b_art.relative_storage_key).read_bytes().decode()
        )
        numeric_art = (
            db.query(Artifact)
            .filter_by(conversation_id=uuid.UUID(conversation_id), display_name="numeric_out.json")
            .one()
        )
        numeric_payload = json.loads(
            (journey.storage_root / numeric_art.relative_storage_key).read_bytes().decode()
        )

    assert step_b_payload == {"b": 2}
    assert numeric_payload == {"value": 110.0}

    # Verify assess_next paid a moment on every post-verify outcome: continue
    # after step_a (step_b still eligible), repair three times on repair_step,
    # and needs_input on needs_step. The stage's own prompt names the step and
    # the steps still eligible, so the request itself shows what it offered.
    assess_prompts = [
        str(msgs[-1].get("content") or "")
        for msgs in journey.transport.observed_messages
        if msgs and "Stage: assess next step outcome." in str(msgs[-1].get("content") or "")
    ]
    assert len(assess_prompts) == 6, f"assess_next paid {len(assess_prompts)} moments, not 6"
    assert any(
        "Step step_a verified" in prompt and "['step_b']" in prompt
        for prompt in assess_prompts
    ), "step_a's verified moment offered no continue action"
    assert sum(1 for prompt in assess_prompts if "Step repair_step verified" in prompt) == 3, (
        "the repair loop chose a different number of repair actions"
    )
    assert any(
        "Step needs_step verified" in prompt for prompt in assess_prompts
    ), "needs_step's verified moment chose no needs_input action"


def test_publish_plan_scope_and_mode_gating(monkeypatch, tmp_path):
    """publish_plan gates expanded_scope in both modes, material/initial in copilot, never material/repair in auto."""
    from types import SimpleNamespace

    from src.openship.capabilities.catalog import list_capability_manifests
    from src.openship.capabilities.contracts import CapabilityRef
    from src.openship.providers.contracts import RunLimits, RunModelConfig
    from src.openship.runs.nodes.planning import build_nodes as build_planning_nodes
    from src.openship.runs.sessions.runtime import SessionRuntime
    from src.openship.runs.tasks.v6_contracts import TaskPlanV2, TaskStepV2
    from tests.test_v6_native_plan import _lane

    manifests = {item.id: item for item in list_capability_manifests()}

    def _ref(cap_id: str) -> CapabilityRef:
        m = manifests[cap_id]
        return CapabilityRef(id=m.id, version=m.version, manifest_digest=m.manifest_digest)

    search_ref = _ref("brave_web_search")
    read_ref = _ref("workspace_read_file")

    def _run_publish_sequence(mode: str):
        lane = _lane(monkeypatch, tmp_path, with_upload=False, content="Research Dell laptops")
        execution = lane["execution"].model_copy(
            update={
                "allowed_capabilities": (search_ref, read_ref),
                "task_context": lane["execution"].task_context.model_copy(update={"mode": mode}),
            }
        )
        with TestSessionLocal() as db:
            run_row = db.get(Run, lane["run_id"])
            run_row.execution_configuration = execution.model_dump_json()
            db.commit()

        runtime = SessionRuntime(
            owner=None,
            claim=lane["claim"],
            execution=execution,
            model_config=RunModelConfig.model_construct(
                schema_version=1,
                primary=SimpleNamespace(id="primary", profile_revision="r" * 64, model="fixture"),
                fallbacks=(),
                limits=RunLimits(),
            ),
            session_factory=TestSessionLocal,
            clients=SimpleNamespace(),
            run_id=lane["run_id"],
        )
        plan_nodes = build_planning_nodes(runtime_factory=lambda: runtime)
        task_id = uuid.uuid5(lane["session_id"], "task:" + str(lane["run_id"]))

        p1 = TaskPlanV2(
            task_id=task_id,
            revision=1,
            goal="Research Dell laptops",
            summary="Initial search",
            steps=(
                TaskStepV2(
                    id="s1",
                    title="Search Dell",
                    capability=search_ref,
                    runtime_params={"query": "dell"},
                ),
            ),
        )
        out1 = plan_nodes["publish_plan"](
            {"task_id": str(task_id), "plan": p1.model_dump(mode="json"), "cursor": {"new_turn_plan": True}}
        )

        # Repair: runtime_params refinement only
        p2 = p1.model_copy(
            update={
                "revision": 2,
                "steps": (
                    p1.steps[0].model_copy(update={"runtime_params": {"query": "refurbished dell"}}),
                ),
            }
        )
        out2 = plan_nodes["publish_plan"](
            {"task_id": str(task_id), "plan": p2.model_dump(mode="json"), "cursor": {"new_turn_plan": False}}
        )

        # Material: adding read-only step using already-present capability (brave_web_search)
        p3 = p2.model_copy(
            update={
                "revision": 3,
                "steps": (
                    p2.steps[0],
                    TaskStepV2(
                        id="s2",
                        title="Second search",
                        dependencies=("s1",),
                        capability=search_ref,
                        runtime_params={"query": "dell latitude"},
                    ),
                ),
            }
        )
        out3 = plan_nodes["publish_plan"](
            {"task_id": str(task_id), "plan": p3.model_dump(mode="json"), "cursor": {"new_turn_plan": False}}
        )

        # Expanded scope: adding a new capability ID (workspace_read_file) not in p3
        p4 = p3.model_copy(
            update={
                "revision": 4,
                "steps": (
                    *p3.steps,
                    TaskStepV2(
                        id="s3",
                        title="Read file",
                        dependencies=("s2",),
                        capability=read_ref,
                    ),
                ),
            }
        )
        out4 = plan_nodes["publish_plan"](
            {"task_id": str(task_id), "plan": p4.model_dump(mode="json"), "cursor": {"new_turn_plan": False}}
        )
        return out1, out2, out3, out4

    auto_1, auto_2, auto_3, auto_4 = _run_publish_sequence("auto")
    assert auto_1["cursor"]["stage"] == "task_step"
    assert auto_2["cursor"]["stage"] == "task_step" and auto_2["cursor"]["revision_class"] == "repair"
    assert auto_3["cursor"]["stage"] == "task_step" and auto_3["cursor"]["revision_class"] == "material"
    assert auto_4["cursor"]["stage"] == "plan_gate" and auto_4["cursor"]["revision_class"] == "expanded_scope"

    cop_1, cop_2, cop_3, cop_4 = _run_publish_sequence("copilot")
    assert cop_1["cursor"]["stage"] == "plan_gate"
    assert cop_2["cursor"]["stage"] == "task_step" and cop_2["cursor"]["revision_class"] == "repair"
    assert cop_3["cursor"]["stage"] == "plan_gate" and cop_3["cursor"]["revision_class"] == "material"
    assert cop_4["cursor"]["stage"] == "plan_gate" and cop_4["cursor"]["revision_class"] == "expanded_scope"
