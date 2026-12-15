"""SQLite v6 run context continuity suite across steps, turns, and projection caps."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from src.openship.artifacts.contracts import ArtifactRef
from src.openship.artifacts.filesystem import LocalArtifactStore
from src.openship.artifacts.models import Artifact
from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.config import settings
from src.openship.execution.admission import resolve_chat_inputs
from src.openship.runs.models import Run
from src.openship.runs.queue import Claim
from src.openship.runs.sessions.evidence import (
    build_stage_catalog,
    read_projected_bytes,
    resolve_inspected_projection,
)
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.allowances import TaskAllowanceRecord
from src.openship.runs.tasks.inputs import bind_task_input
from src.openship.runs.tasks.models import TaskDecisionRecord, TaskRecord
from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
from src.openship.workspace.models import Project
from tests.conftest import TestSessionLocal
from tests.fixtures.planning_v2.native_journey import NativeJourney

_STEP1_SOURCE = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "rows = list(csv.DictReader((Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv')"
    ".read_text(encoding='utf-8').splitlines()))\n"
    "values = [int(row['wage']) for row in rows]\n"
    "payload = {'count': len(values), 'total_wage': sum(values), 'avg_wage': sum(values) / len(values), 'step1_marker': 'S1_OK'}\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
    "(out / 'step1_stats.json').write_text(json.dumps(payload), encoding='utf-8')\n"
)

_STEP2_SOURCE = (
    "import json, os\n"
    "from pathlib import Path\n"
    "stats = json.loads((Path(os.environ['OPENSHIP_INPUT_DIR']) / 'step1_stats.json')"
    ".read_text(encoding='utf-8'))\n"
    "avg = stats['total_wage'] / stats['count']\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
    "(out / 'final_report.json').write_text("
    "json.dumps({'avg_wage': avg, 'from_marker': stats['step1_marker']}), encoding='utf-8')\n"
)

_UNVERIFIED_TURN2_SOURCE = (
    "import json, os\n"
    "from pathlib import Path\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
    "(out / 'turn2_stats.json').write_text(json.dumps({'incomplete': True}), encoding='utf-8')\n"
)

_TURN2_REPAIR_SOURCE = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "rows = list(csv.DictReader((Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv')"
    ".read_text(encoding='utf-8').splitlines()))\n"
    "total = sum(int(row['wage']) for row in rows)\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
    "(out / 'turn2_stats.json').write_text("
    "json.dumps({'total_wage': total, 'marker': 'T2_OK'}), encoding='utf-8')\n"
)

_TURN3_TRANSFORM_SOURCE = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "in_dir = Path(os.environ['OPENSHIP_INPUT_DIR'])\n"
    "stats = json.loads((in_dir / 'step1_stats.json').read_text(encoding='utf-8'))\n"
    "rows = list(csv.DictReader((in_dir / 'wages.csv').read_text(encoding='utf-8').splitlines()))\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
    "(out / 'turn3_scaled.json').write_text("
    "json.dumps({'doubled_total': stats['total_wage'] * 2, 'raw_rows': len(rows)}), encoding='utf-8')\n"
)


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


def _python_step_entry(source: str, input_ids: dict[str, str], output_media: dict[str, str]) -> dict:
    return _tool_entry(
        "python_execute",
        {"source": source, "input_ids": input_ids, "output_media": output_media},
    )


def _text_entry(contains: str, reply: str) -> dict:
    return {
        "expects": {"contains": [contains]},
        "answer": {"parts": [reply], "finish_reason": "stop", "usage": [200, 20, 220]},
    }


def _install_dynamic_artifact_resolver(journey: NativeJourney) -> None:
    """Resolve ``@conv_artifact:<display_name>`` placeholders from committed DB rows."""
    orig_create = journey.transport.create

    async def _wrapped_create(**kwargs):
        with TestSessionLocal() as db:
            rows = (
                db.query(Artifact)
                .filter_by(conversation_id=uuid.UUID(journey.conversation_id), status="ready")
                .all()
            )
            by_name = {row.display_name: str(row.id) for row in rows}
        idx = journey.transport._consumed
        if idx < len(journey.transport._responses):
            entry = journey.transport._responses[idx]
            tc = (entry.get("answer") or {}).get("tool_call") or {}
            input_ids = (tc.get("arguments") or {}).get("input_ids") or {}
            for alias, ref in list(input_ids.items()):
                if isinstance(ref, str) and ref.startswith("@conv_artifact:"):
                    name = ref.split(":", 1)[1]
                    if name in by_name:
                        input_ids[alias] = by_name[name]
        return await orig_create(**kwargs)

    journey.transport.create = _wrapped_create


def _find_observed_messages(journey: NativeJourney, needle: str) -> tuple[dict, ...]:
    for msgs in journey.transport.observed_messages:
        if msgs and needle in str(msgs[-1].get("content") or ""):
            return msgs
    raise AssertionError(f"no observed request with last message containing {needle!r}")


def _confirm_open_plan_if_waiting(
    client, authorized_client, journey: NativeJourney, conversation_id: str, run_id: str
) -> None:
    with TestSessionLocal() as db:
        req = (
            db.query(TaskDecisionRecord)
            .filter_by(run_id=uuid.UUID(run_id), state="open", schema_version=2)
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


def test_step2_consumes_step1_output_and_observation_without_manual_reattach(
    client, authorized_client, monkeypatch, tmp_path
):
    """Scenario 1: Step 2 reads Step 1's generated artifact and sees Step 1 observation."""
    script = (
        _interpret_entry("task", "Run a two-step calculation over wages.csv."),
        _plan_entry(
            "Compute step1 stats then derive final_report.json",
            [
                {
                    "id": "step1",
                    "title": "Compute intermediate stats",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["step1_stats.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "step1-shape",
                            "kind": "json_shape",
                            "required": True,
                            "output_alias": "step1_stats.json",
                            "required_keys": ["count", "total_wage", "step1_marker"],
                        }
                    ],
                },
                {
                    "id": "step2",
                    "title": "Derive final report from step1",
                    "capability": "python_execute",
                    "dependencies": ["step1"],
                    "input_names": [],
                    # The producer's published alias is a declared input, not
                    # only a name the call carries: a call-named artifact
                    # without a committed workspace-read behind it is refused
                    # as task_input_workspace_read_required, so the edge this
                    # scenario is about enters the way the maintained rule
                    # admits it - a step_output selector over the earlier step.
                    "input_selectors": [{"step_id": "step1", "alias": "step1_stats.json"}],
                    "output_aliases": ["final_report.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "step2-shape",
                            "kind": "json_shape",
                            "required": True,
                            "output_alias": "final_report.json",
                            "required_keys": ["avg_wage", "from_marker"],
                        }
                    ],
                },
            ],
        ),
        _python_step_entry(
            _STEP1_SOURCE,
            {"wages.csv": "@upload:0"},
            {"step1_stats.json": "application/json"},
        ),
        _python_step_entry(
            _STEP2_SOURCE,
            {"step1_stats.json": "@conv_artifact:step1_stats.json"},
            {"final_report.json": "application/json"},
        ),
        _text_entry("Stage: synthesize final verified answer", "Two-step report ready."),
    )
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: script,
    )
    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns", tools=True
    )
    journey.enable_sandbox()
    journey.set_agent_mode("auto", expected_revision=1)
    conversation_id = journey.create_conversation(title="Step 1 -> Step 2 continuity")
    _install_dynamic_artifact_resolver(journey)
    wages_id = journey.upload_csv("wages.csv", "city,wage\nAustin,100\nBoston,120\n")

    run_id = journey.submit_turn(
        "Compute step 1 stats and step 2 final_report.json",
        artifact_ids=[wages_id],
    )
    assert journey.drain() == [True]

    with TestSessionLocal() as db:
        run = db.get(Run, uuid.UUID(run_id))
        assert run is not None and run.status == "completed"
        step1_art = (
            db.query(Artifact)
            .filter_by(conversation_id=uuid.UUID(conversation_id), display_name="step1_stats.json")
            .one()
        )
        final_art = (
            db.query(Artifact)
            .filter_by(conversation_id=uuid.UUID(conversation_id), display_name="final_report.json")
            .one()
        )
        final_payload = json.loads(
            (journey.storage_root / final_art.relative_storage_key).read_bytes().decode()
        )

    assert final_payload == {"avg_wage": 110.0, "from_marker": "S1_OK"}
    step2_msgs = _find_observed_messages(journey, "Derive final report from step1")
    joined = "\n".join(str(m.get("content") or "") for m in step2_msgs)
    assert str(step1_art.id) in joined
    assert "step1_stats.json" in joined
    assert "S1_OK" in joined


def test_turn2_followup_history_in_assess_next_and_synthesize(
    client, authorized_client, monkeypatch, tmp_path
):
    """Scenario 2: Turn 2 assess_next and synthesize_answer receive Turn 1 tool history and artifact bytes."""
    script = (
        # Turn 1 (task): compute step1_stats.json from uploaded wages.csv
        _interpret_entry("task", "Compute Turn 1 wage stats."),
        _plan_entry(
            "Compute step1_stats.json",
            [
                {
                    "id": "step1",
                    "title": "Compute Turn 1 stats",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["step1_stats.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "step1-shape",
                            "kind": "json_shape",
                            "required": True,
                            "output_alias": "step1_stats.json",
                            "required_keys": ["count", "total_wage", "step1_marker"],
                        }
                    ],
                }
            ],
        ),
        _python_step_entry(
            _STEP1_SOURCE,
            {"wages.csv": "@upload:0"},
            {"step1_stats.json": "application/json"},
        ),
        _text_entry("Stage: synthesize final verified answer", "Turn 1 stats ready."),
        # Turn 2 (task, artifact_ids=()): exploratory workspace_read -> assess_next -> finish -> synthesize
        _interpret_entry("task", "Inspect Turn 1 outputs in Turn 2."),
        _plan_entry(
            "Inspect the Turn 1 stats saved in the workspace",
            [
                {
                    "id": "step1",
                    "title": "List saved files",
                    "capability": "workspace_read",
                    "output_aliases": ["workspace-list.json"],
                }
            ],
        ),
        _tool_entry("workspace_read", {"operation": "list_dir", "path": ".", "limit": 20}),
        {
            "expects": {"contains": ["Stage: assess next step outcome."]},
            "answer": {
                "parts": [json.dumps({"action": "finish", "reason": "Turn 1 outputs verified."})],
                "finish_reason": "stop",
                "usage": [200, 30, 230],
            },
        },
        _text_entry("Stage: synthesize final verified answer", "Turn 2 confirmed Turn 1 stats."),
    )
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: script,
    )
    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns", tools=True
    )
    journey.enable_sandbox()
    journey.enable_workspace()
    journey.set_agent_mode("auto", expected_revision=1)
    conv_id = journey.create_conversation(title="Turn 2 history in assess_next/synthesize")
    journey.seed_workspace_file("wages.csv", "city,wage\nAustin,100\nBoston,120\n")
    wages_id = journey.upload_csv("wages.csv", "city,wage\nAustin,100\nBoston,120\n")

    # Turn 1
    run_id = journey.submit_turn("Turn 1 compute stats", artifact_ids=[wages_id])
    assert journey.drain() == [True]

    # Turn 2 (no artifact re-attachment)
    assert journey.submit_turn("Turn 2 inspect Turn 1 stats", artifact_ids=()) == run_id
    assert journey.drain() == [True]
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conv_id, run_id)

    assess_msgs = _find_observed_messages(journey, "Stage: assess next step outcome.")
    assert assess_msgs[0]["role"] == "system"
    assert [m["role"] for m in assess_msgs[:5]] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    assess_text = "\n".join(str(m.get("content") or "") for m in assess_msgs)
    assert "Turn 1 compute stats" in assess_text
    assert "Turn 1 stats ready." in assess_text
    assert "step1_stats.json" in assess_text
    assert "S1_OK" in assess_text

    synth_msgs = [
        msgs
        for msgs in journey.transport.observed_messages
        if msgs and "Stage: synthesize final verified answer" in str(msgs[-1].get("content") or "")
    ][-1]
    assert synth_msgs[0]["role"] == "system"
    assert [m["role"] for m in synth_msgs[:5]] == [
        "system",
        "user",
        "assistant",
        "tool",
        "assistant",
    ]
    synth_text = "\n".join(str(m.get("content") or "") for m in synth_msgs)
    assert "Turn 1 compute stats" in synth_text
    assert "Turn 2 inspect Turn 1 stats" in synth_text
    assert "S1_OK" in synth_text
    assert "Austin,100" in synth_text


def test_turn3_transforms_turn1_artifacts_without_reupload_and_refuses_cross_conv_and_tampered(
    client, authorized_client, monkeypatch, tmp_path
):
    """Scenario 3: Turn 3 transforms Turn 1 uploaded/generated artifacts without re-upload; cross-conv & tampered refused."""
    script = (
        # Turn 1 (task): generate step1_stats.json from uploaded wages.csv
        _interpret_entry("task", "Compute Turn 1 stats."),
        _plan_entry(
            "Compute step1_stats.json",
            [
                {
                    "id": "step1",
                    "title": "Compute Turn 1 stats",
                    "capability": "python_execute",
                    "input_names": ["wages.csv"],
                    "output_aliases": ["step1_stats.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "step1-shape",
                            "kind": "json_shape",
                            "required": True,
                            "output_alias": "step1_stats.json",
                            "required_keys": ["count", "total_wage", "step1_marker"],
                        }
                    ],
                }
            ],
        ),
        _python_step_entry(
            _STEP1_SOURCE,
            {"wages.csv": "@upload:0"},
            {"step1_stats.json": "application/json"},
        ),
        _text_entry("Stage: synthesize final verified answer", "Turn 1 stats ready."),
        # Turn 2 (chat)
        _interpret_entry("informational", "Acknowledge Turn 1 stats."),
        _text_entry("Turn 2 note", "Noted.\nBasis: conversational"),
        # Turn 3 (task, artifact_ids=()): transform Turn 1 uploaded + generated artifacts
        _interpret_entry("task", "Transform Turn 1 artifacts without re-uploading."),
        _plan_entry(
            "Transform Turn 1 artifacts into a doubled total",
            [
                {
                    "id": "step1",
                    "title": "Double Turn 1 total",
                    "capability": "python_execute",
                    "input_names": ["step1_stats.json", "wages.csv"],
                    "output_aliases": ["turn3_scaled.json"],
                    "reviewed_checks": [
                        {
                            "criterion_id": "turn3-shape",
                            "kind": "json_shape",
                            "required": True,
                            "output_alias": "turn3_scaled.json",
                            "required_keys": ["doubled_total", "raw_rows"],
                        }
                    ],
                }
            ],
        ),
        _python_step_entry(
            _TURN3_TRANSFORM_SOURCE,
            {"step1_stats.json": "@conv_artifact:step1_stats.json", "wages.csv": "@upload:0"},
            {"turn3_scaled.json": "application/json"},
        ),
        _text_entry("Stage: synthesize final verified answer", "Turn 3 doubled total to 440."),
    )
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: script,
    )
    journey = NativeJourney(
        monkeypatch, client, authorized_client, tmp_path, scenario="ordinary-two-turns", tools=True
    )
    journey.enable_sandbox()
    journey.set_agent_mode("auto", expected_revision=1)
    conv_a = journey.create_conversation(title="Turn 3 artifact reuse")
    _install_dynamic_artifact_resolver(journey)
    wages_id = journey.upload_csv("wages.csv", "city,wage\nAustin,100\nBoston,120\n")

    # Turn 1
    run_id = journey.submit_turn("Turn 1 compute stats", artifact_ids=[wages_id])
    assert journey.drain() == [True]

    # Turn 2
    assert journey.submit_turn("Turn 2 note", artifact_ids=()) == run_id
    assert journey.drain() == [True]

    # Turn 3 (no re-upload)
    assert journey.submit_turn("Turn 3 transform Turn 1 artifacts", artifact_ids=()) == run_id
    assert journey.drain() == [True]
    _confirm_open_plan_if_waiting(client, authorized_client, journey, conv_a, run_id)

    with TestSessionLocal() as db:
        run_obj = db.get(Run, uuid.UUID(run_id))
        assert run_obj is not None and run_obj.status == "completed"
        scaled = (
            db.query(Artifact)
            .filter_by(conversation_id=uuid.UUID(conv_a), display_name="turn3_scaled.json")
            .one()
        )
        step1_art = (
            db.query(Artifact)
            .filter_by(conversation_id=uuid.UUID(conv_a), display_name="step1_stats.json")
            .one()
        )
        scaled_data = json.loads(
            (journey.storage_root / scaled.relative_storage_key).read_bytes().decode()
        )
    assert scaled_data == {"doubled_total": 440, "raw_rows": 2}

    # Refusal 1: cross-conversation artifact must be refused
    conv_b_resp = client.post("/api/conversations", json={"title": "Conv B"}, headers=authorized_client)
    assert conv_b_resp.status_code == 201
    conv_b = conv_b_resp.json()["id"]
    foreign_body = b"city,wage\nOther,999\n"
    foreign_resp = client.post(
        f"/api/conversations/{conv_b}/artifacts",
        content=foreign_body,
        headers={
            **authorized_client,
            "Idempotency-Key": str(uuid.uuid4()),
            "Digest": "sha-256=" + base64.b64encode(hashlib.sha256(foreign_body).digest()).decode(),
            "X-Artifact-Name": "foreign.csv",
            "Content-Type": "text/plain",
        },
    )
    assert foreign_resp.status_code == 201
    foreign_data = foreign_resp.json()
    foreign_id = foreign_data["id"]

    # Refusal 1 & 2: cross-conversation and tampered-disk artifacts must be refused
    (journey.storage_root / step1_art.relative_storage_key).write_bytes(b'{"tampered": true}')
    foreign_ref = ArtifactRef(
        id=uuid.UUID(foreign_id),
        sha256=foreign_data["sha256"],
        size_bytes=foreign_data["size_bytes"],
        media_type=foreign_data["media_type"],
    )
    tampered_ref = ArtifactRef(
        id=step1_art.id,
        sha256=step1_art.sha256,
        size_bytes=step1_art.size_bytes,
        media_type=step1_art.media_type,
    )
    with TestSessionLocal() as db:
        run_obj = db.get(Run, uuid.UUID(run_id))
        conv_obj = db.get(Conversation, uuid.UUID(conv_a))
        task_obj = db.query(TaskRecord).filter_by(run_id=uuid.UUID(run_id)).one()
        assert run_obj is not None and conv_obj is not None
        lease_until = datetime.now(UTC) + timedelta(minutes=5)
        run_obj.status = "running"
        run_obj.lease_expires_at = lease_until
        run_obj.claimed_by = "test-worker"
        db.flush()
        claim = Claim(
            run_id=run_obj.id,
            fence=run_obj.fence,
            lease_until=lease_until,
            worker_id="test-worker",
            user_id=conv_obj.user_id,
        )
        with pytest.raises(HTTPException):
            resolve_chat_inputs(
                db,
                claim=claim,
                requested_ids=(uuid.UUID(foreign_id),),
                selected=(),
            )
        with pytest.raises(HTTPException):
            bind_task_input(
                db,
                claim=claim,
                task_id=task_obj.id,
                plan_revision=task_obj.current_revision,
                step_id="step1",
                artifact=foreign_ref,
                purpose="foreign.csv",
            )
        with pytest.raises(HTTPException):
            resolve_chat_inputs(
                db,
                claim=claim,
                requested_ids=(step1_art.id,),
                selected=(),
            )
        with pytest.raises(HTTPException):
            bind_task_input(
                db,
                claim=claim,
                task_id=task_obj.id,
                plan_revision=task_obj.current_revision,
                step_id="step1",
                artifact=tampered_ref,
                purpose="step1_stats.json",
            )
        db.rollback()

    with TestSessionLocal() as db:
        session_obj = (
            db.query(ConversationSession)
            .filter_by(conversation_id=uuid.UUID(conv_a))
            .one()
        )
        catalog = build_stage_catalog(
            db,
            session_id=session_obj.id,
            run_id=uuid.UUID(run_id),
            execution=ExecutionConfigV6.model_construct(
                selected_artifacts=(),
                conversation_artifacts=(),
            ),
        )
        projection = resolve_inspected_projection(db, catalog)
    excerpts = read_projected_bytes(projection)
    tampered_tokens = [ref.token for ref in catalog.refs if ref.id == step1_art.id]
    assert tampered_tokens
    assert tampered_tokens[0] not in excerpts


def test_read_projected_bytes_enforces_4096_24_refs_and_model_max_context_bytes(tmp_path):
    """Scenario 4: read_projected_bytes enforces 4096 B/ref, 24 refs, and model_max_context_bytes."""
    root = tmp_path / "artifacts"
    storage_id = uuid.uuid4()
    store = LocalArtifactStore(root, storage_id)
    store.initialize()

    old_root = settings.artifact_root
    old_storage_id = settings.artifact_storage_id
    settings.artifact_root = root
    settings.artifact_storage_id = storage_id
    try:
        with TestSessionLocal() as db:
            suffix = uuid.uuid4().hex[:8]
            user = User(username=f"proj_{suffix}", email=f"proj_{suffix}@test", password_hash="x")
            db.add(user)
            db.flush()
            project = Project(owner_user_id=user.id, name=suffix)
            db.add(project)
            db.flush()
            conv = Conversation(user_id=user.id, project_id=project.id, title="proj", agent_runtime="v6")
            db.add(conv)
            db.flush()
            session = ConversationSession(
                id=uuid.uuid4(),
                conversation_id=conv.id,
                project_id=project.id,
                epoch=1,
                graph_version=6,
                state_version=2,
                status="idle",
                input_frontier=1,
            )
            db.add(session)
            db.flush()
            run = Run(
                conversation_id=conv.id,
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
                Message(
                    conversation_id=conv.id,
                    run_id=run.id,
                    role="user",
                    content="Inspect 26 artifacts",
                )
            )
            for idx in range(26):
                aid = uuid.uuid4()
                payload = (f"{idx:02d}-" * 2000).encode("utf-8")[:6000]
                sha = hashlib.sha256(payload).hexdigest()
                db.add(
                    Artifact(
                        id=aid,
                        conversation_id=conv.id,
                        project_id=project.id,
                        kind="upload",
                        media_type="text/plain",
                        display_name=f"doc-{idx:02d}.txt",
                        size_bytes=len(payload),
                        sha256=sha,
                        relative_storage_key=f"{aid}/content",
                        status="ready",
                        source="upload",
                    )
                )
                store.publish_file(
                    store.stage(
                        aid,
                        (payload,),
                        ArtifactRef(id=aid, sha256=sha, size_bytes=len(payload), media_type="text/plain"),
                        project_id=project.id,
                        conversation_id=conv.id,
                    ),
                    f"{aid}/content",
                )
            db.commit()

            catalog = build_stage_catalog(
                db,
                session_id=session.id,
                run_id=run.id,
                execution=ExecutionConfigV6.model_construct(
                    selected_artifacts=(),
                    conversation_artifacts=(),
                ),
            )
            projection = resolve_inspected_projection(db, catalog)

        assert len(projection) == 24
        default_excerpts = read_projected_bytes(projection)
        assert len(default_excerpts) == 24
        for excerpt, full_size in default_excerpts.values():
            assert len(excerpt) == 4096
            assert full_size == 6000

        budgeted = read_projected_bytes(projection, model_max_context_bytes=5000)
        assert len(budgeted) == 2
        sizes = [len(excerpt) for excerpt, _ in budgeted.values()]
        assert sizes == [4096, 904]
        assert sum(sizes) == 5000
        assert read_projected_bytes(projection, model_max_context_bytes=0) == {}
    finally:
        settings.artifact_root = old_root
        settings.artifact_storage_id = old_storage_id
