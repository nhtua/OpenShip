"""The v6-native repair and discovery legs on a test-owned PostgreSQL schema.

The credential-free halves in :mod:`tests.test_v6_native_repair` run these
scenarios over SQLite; this module re-runs them where the durable ledger and
the checkpoint guard share ONE real database: the application's session
factory is the owned ``planning_v2_test_<32 hex>`` schema inside
``openship_test``, and no saver is injected, so the production worker builds
its own :class:`GuardedPostgresSaver` on its own connection to that schema.

Nothing here seeds a task, plan, attempt, operation, source or verdict row and
no report is inserted by hand: the upload door, real inbox admission, the
maintained queue claim and the real worker mint and version every row below.
Each published report is read back over the wire as the bytes the product
persisted (a failed operation's ``result_json`` re-validates as
:class:`FailedPythonReportV1`, and its retained diagnostic artifact is read
from the store and rehashed), each corrected program is a new
:class:`SourceVersion` row whose parent is the version it replaced, and each
re-plan is a second :class:`TaskPlanRecord` revision the verifier read.

LEG CONTRACT: credential-marked. Without
``OPENSHIP_TEST_PLANNING_V2_POSTGRES=1`` and an authorized ``TEST_POSTGRES_URL``
the lane skips before any credential resolution, connection, subprocess or
sandbox access; with them every node below runs on an owned schema and stays
green. The only replaced edges are external, exactly as in the credential-free
halves: the model SDK transport (a pre-generated static script) and the sandbox
transport (a local replay of the staged bytes).
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import sys
import uuid

import pytest
from sqlalchemy import text as sa_text

from src.openship.artifacts.models import Artifact
from src.openship.chat.models import Message
from src.openship.config import settings
from src.openship.execution.models import ToolOperation
from src.openship.execution.python_publication import FailedPythonReportV1
from src.openship.runs.models import Event
from src.openship.runs.tasks.models import (
    TaskPlanRecord,
    TaskRecord,
    TaskStepAttempt,
)
from src.openship.runs.tasks.v6_contracts import parse_canonical_plan
from src.openship.sandboxes.source_versions import SourceVersion
from tests.fixtures.planning_v2.native_journey import NativeJourney
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    open_pg_scope,
    require_lane,
)

pytestmark = [pytest.mark.postgres, pytest.mark.owned_planning_v2_scope]

#: The three wages the reviewed CSV carries; their mean is what a verified
#: step's published result.json must say, read from the stored bytes.
_WAGES_CSV = "city,wage\nAlder,20\nBirch,30\nCedar,55\n"
_EXPECTED_MEAN = 35.0

#: The program the product's FIRST attempt carries: it reads a column the
#: header does not have, so the failure is a real KeyError the product must
#: diagnose from its own published report.
_BAD_KEY_SOURCE = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
    "    rows = list(csv.DictReader(f))\n"
    "vals = [float(r['salary']) for r in rows]\n"
    "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text(\n"
    "    json.dumps({'mean': sum(vals) / len(vals)}))\n"
)

#: The corrected program: the right column, plus a real 4x4 PNG the reviewed
#: ``image_structure`` criterion must decode for the step to land verified.
_GOOD_KEY_SOURCE = (
    "import csv, json, os, struct, zlib\n"
    "from pathlib import Path\n"
    "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
    "    rows = list(csv.DictReader(f))\n"
    "vals = [float(r['wage']) for r in rows]\n"
    "out = Path(os.environ['OPENSHIP_OUTPUT_DIR'])\n"
    "(out / 'result.json').write_text(json.dumps({'mean': sum(vals) / len(vals)}))\n"
    "w, h = 4, 4\n"
    "ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)\n"
    "raw = b''.join(b'\\x00' + b'\\x1f\\x8b\\x23' * w for _ in range(h))\n"
    "idat = zlib.compress(raw)\n"
    "def _chunk(t, d):\n"
    "    body = t + d\n"
    "    return struct.pack('>I', len(d)) + body + struct.pack('>I', zlib.crc32(body) & 0xFFFFFFFF)\n"
    "png = (b'\\x89PNG\\r\\n\\x1a\\n' + _chunk(b'IHDR', ihdr) + _chunk(b'IDAT', idat) + _chunk(b'IEND', b''))\n"
    "(out / 'chart.png').write_bytes(png)\n"
)

#: Zero-exit but WRONG: nothing crashed, yet the reviewed numeric key is absent,
#: so the step stays unverified and the product repairs the same logical step.
_WRONG_RESULT_SOURCE = (
    "import json, os\n"
    "from pathlib import Path\n"
    "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text(\n"
    "    json.dumps({'stats': {'mean': 35.0}}))\n"
)

_GOOD_RESULT_SOURCE = (
    "import csv, json, os\n"
    "from pathlib import Path\n"
    "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
    "    rows = list(csv.DictReader(f))\n"
    "vals = [float(r['wage']) for r in rows]\n"
    "(Path(os.environ['OPENSHIP_OUTPUT_DIR']) / 'result.json').write_text(\n"
    "    json.dumps({'mean': sum(vals) / len(vals)}))\n"
)


def _fail_key(col: str) -> str:
    return (
        "import csv, os\n"
        "from pathlib import Path\n"
        "with open(Path(os.environ['OPENSHIP_INPUT_DIR']) / 'wages.csv') as f:\n"
        "    rows = list(csv.DictReader(f))\n"
        f"_ = rows[0][{col!r}]\n"
    )


def _decoded_png_dimensions(data: bytes) -> tuple[int, int]:
    """The IHDR width/height of a PNG - the product's own chart bytes."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "not a PNG signature"
    assert data[12:16] == b"IHDR", "IHDR chunk must lead"
    return struct.unpack(">II", data[16:24])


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


def _journey(scope, monkeypatch, client, authorized_client, tmp_path, responses, **kwargs):
    """The maintained journey over the owned schema: no saver, real worker."""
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

    script = list(responses)
    monkeypatch.setattr(
        "tests.fixtures.planning_v2.native_journey.load_script",
        lambda _scenario: script,
    )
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
        **kwargs,
    )
    journey.enable_sandbox()
    conversation_id = journey.create_conversation(title="Slice 5C-2 repair lane")
    journey.upload_csv("wages.csv", _WAGES_CSV)
    journey.set_agent_mode("auto")
    return journey, conversation_id


def _ledger(scope, conversation_id):
    """The durable rows this journey's conversation owns, read back over the wire."""
    with scope.sessions() as db:
        cid = uuid.UUID(conversation_id)
        task = db.query(TaskRecord).filter_by(conversation_id=cid).one_or_none()
        operations = (
            db.query(ToolOperation)
            .filter_by(conversation_id=cid)
            .order_by(ToolOperation.created_at)
            .all()
        )
        attempts = sources = plan_rows = []
        if task is not None:
            attempts = (
                db.query(TaskStepAttempt)
                .filter_by(task_id=task.id)
                .order_by(TaskStepAttempt.plan_revision, TaskStepAttempt.ordinal)
                .all()
            )
            sources = (
                db.query(SourceVersion)
                .filter_by(task_id=task.id)
                .order_by(SourceVersion.version)
                .all()
            )
            plan_rows = (
                db.query(TaskPlanRecord)
                .filter_by(task_id=task.id)
                .order_by(TaskPlanRecord.revision)
                .all()
            )
        events = db.query(Event).filter_by(
            conversation_id=cid, type="task.repair_exhausted"
        ).all()
        messages = (
            db.query(Message).filter_by(conversation_id=cid).order_by(Message.created_at).all()
        )
    return {
        "task": task,
        "operations": operations,
        "attempts": attempts,
        "sources": sources,
        "plan_rows": plan_rows,
        "exhaustion_events": events,
        "messages": messages,
    }


def _guarded_view(scope, conversation_id):
    """The guarded saver's durable rows for this conversation's own thread.

    Receipts only :class:`GuardedPostgresSaver` can author, the checkpoint rows
    it wrote inside its guarded transactions, and the session head it accepted.
    """
    with scope.engine.connect() as connection:
        checkpoints = connection.execute(
            sa_text(
                "SELECT thread_id, checkpoint_ns, checkpoint_id,"
                " parent_checkpoint_id, type FROM checkpoints"
            )
        ).fetchall()
        blobs = connection.execute(
            sa_text("SELECT thread_id, checkpoint_ns, channel FROM checkpoint_blobs")
        ).fetchall()
        receipts = connection.execute(
            sa_text(
                "SELECT session_id, parent_checkpoint_id, checkpoint_id,"
                " write_digest, checkpoint_digest FROM session_checkpoint_receipts"
            )
        ).fetchall()
        heads = connection.execute(
            sa_text(
                "SELECT id, conversation_id, accepted_checkpoint_id"
                " FROM conversation_sessions"
            )
        ).fetchall()
    cid = str(uuid.UUID(conversation_id))
    threads = {str(row[0]) for row in checkpoints} | {str(row[0]) for row in blobs}
    own = [row for row in heads if str(row[1]) == cid]
    assert len(own) == 1, "one session owns the whole journey"
    head = own[0][2]
    return {
        "checkpoint_ids": {str(row[2]) for row in checkpoints},
        "threads": threads,
        "session_thread": str(own[0][0]),
        "head": str(head) if head is not None else None,
        "receipts": sorted(tuple(str(value) for value in row) for row in receipts),
        "blob_rows": len(blobs),
    }


def _checkpoints_survive_worker_replacement(journey, scope, conversation_id):
    """The replacement worker reads the SAME guarded chain the journey left."""
    before = _guarded_view(scope, conversation_id)
    restarts_before = journey.worker_restarts
    assert before["receipts"], "the guarded saver authored receipts of its own"
    assert before["checkpoint_ids"], "the guarded saver persisted checkpoint rows"
    assert before["head"] in before["checkpoint_ids"], (
        "the session's accepted head is a row the guarded saver persisted"
    )
    assert before["threads"] == {before["session_thread"]}, (
        "every checkpoint row this journey wrote lives on the one session thread"
    )
    journey.restart_worker()
    assert journey.worker_restarts == restarts_before + 1, (
        "the replacement boundary replaced the worker exactly once"
    )
    assert journey.saver is None, "the companion injected no saver anywhere"
    after = _guarded_view(scope, conversation_id)
    assert after == before, (
        "the replacement worker wrote nothing of its own: the durable guarded"
        " chain stays exactly as the replaced worker left it"
    )
    return before


def _interpret_task_response(intent="Compute the mean wage into result.json"):
    return {
        "expects": {"contains": ["Stage: interpret"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "assessment": {
                            "classification": "task",
                            "explanation": f"reasoning: multi-step — {intent}",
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
        },
    }


def _single_python_plan_response(*, required_keys=None, output_aliases=None):
    steps = [
        {
            "id": "compute",
            "title": "Compute the mean wage into result.json",
            "milestone_id": "m1",
            "capability": "python_execute",
            "profile_id": "standard",
            "input_names": ["wages.csv"],
            "output_aliases": output_aliases or ["result.json"],
            "reviewed_checks": [
                {
                    "criterion_id": "check-mean",
                    "kind": "json_shape",
                    "required": True,
                    "required_keys": required_keys or ["mean"],
                    "output_alias": "result.json",
                }
            ],
        }
    ]
    return {
        "expects": {"contains": ["Stage: draft the executable plan"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "plan": {
                            "goal": "Compute the mean wage into result.json under key mean",
                            "summary": "Read wages.csv and write result.json",
                            "constraints": [],
                            "milestones": [
                                {
                                    "id": "m1",
                                    "title": "Compute mean wage",
                                    "phase": "act",
                                    "status": "active",
                                }
                            ],
                            "steps": steps,
                        }
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }


def _keyerror_plan_response():
    """One step reviewed by BOTH a numeric JSON shape AND a real PNG chart."""
    return {
        "expects": {"contains": ["Stage: draft the executable plan"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "plan": {
                            "goal": "Compute the mean wage and draw a wage chart",
                            "summary": "Publish result.json and a chart.png",
                            "constraints": [],
                            "milestones": [
                                {
                                    "id": "m1",
                                    "title": "Compute and chart wages",
                                    "phase": "act",
                                    "status": "active",
                                }
                            ],
                            "steps": [
                                {
                                    "id": "compute",
                                    "title": "Compute the mean wage and draw a wage chart",
                                    "milestone_id": "m1",
                                    "capability": "python_execute",
                                    "profile_id": "standard",
                                    "input_names": ["wages.csv"],
                                    "output_aliases": ["result.json", "chart.png"],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "check-mean",
                                            "kind": "json_shape",
                                            "required": True,
                                            "required_keys": ["mean"],
                                            "output_alias": "result.json",
                                        },
                                        {
                                            "criterion_id": "check-chart",
                                            "kind": "image_structure",
                                            "required": True,
                                            "minimum_width": 2,
                                            "minimum_height": 2,
                                            "output_alias": "chart.png",
                                        },
                                    ],
                                }
                            ],
                        }
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }


def _python_tool_call_response(call_id, source_text, output_media="result.json"):
    return {
        "expects": {"tools_include": ["python_execute"]},
        "answer": {
            "tool_call": {
                "name": "python_execute",
                "arguments": {
                    "profile_id": "standard",
                    "source": source_text,
                    "input_ids": {"wages.csv": "@upload:0"},
                    "output_media": (
                        {"result.json": "application/json", "chart.png": "image/png"}
                        if output_media == "chart.png"
                        else {"result.json": "application/json"}
                    ),
                },
            },
            "finish_reason": "tool_calls",
        },
    }


def _stop_text_entry(text, contains=None):
    return {
        "expects": {"contains": contains} if contains else {},
        "answer": {"parts": [text], "finish_reason": "stop"},
    }


def test_pg_keyerror_repair_publishes_diagnostic_and_versions_source(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """G3 on the owned schema: one product-created worker repairs a KeyError on
    the SAME logical step; the step's verification covers BOTH a numeric JSON
    product AND a real PNG chart. The failed attempt's report is read back as
    the bytes the product persisted - it re-validates as
    :class:`FailedPythonReportV1` and names the retained diagnostic artifact,
    whose stored bytes rehash to the digest the attempt carried - and the
    corrected program is source version 2 whose parent is version 1.
    """
    scope = guarded_lane
    responses = [
        _interpret_task_response("Compute the mean wage and draw a wage chart"),
        _keyerror_plan_response(),
        _python_tool_call_response("call-g1", _BAD_KEY_SOURCE, output_media="chart.png"),
        _stop_text_entry(
            json.dumps(
                {
                    "diagnosis": "KeyError on column 'salary'; the header is 'wage'",
                    "corrected_approach": "Read r['wage'] and also publish a chart.png",
                }
            ),
            contains=["Stage: diagnose settled failure"],
        ),
        _python_tool_call_response("call-g2", _GOOD_KEY_SOURCE, output_media="chart.png"),
        _stop_text_entry(
            "The verified mean wage across wages.csv is 35.0, charted at 4x4.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conversation_id = _journey(scope, monkeypatch, client, authorized_client, tmp_path, responses)

    before = journey.ledger()
    assert (
        before["tasks"]
        == before["plans"]
        == before["step_attempts"]
        == before["operations"]
        == 0
    ), "the connected lane seeds no task, plan, attempt or operation row"

    assert journey.submit("Compute the mean wage and draw a wage chart")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _ledger(scope, conversation_id)
    task = rows["task"]
    assert task is not None
    assert task.status == "completed", (
        f"blocked message: {[m.content for m in rows['messages'] if m.role == 'assistant']}"
    )
    #: A verified step means BOTH required criteria passed - the product's own
    #: verdict over the published bytes, never a test-side verifier call.
    assert json.loads(task.verified_steps_json) == ["compute"]

    operations = rows["operations"]
    assert [op.status for op in operations] == ["failed", "succeeded"]
    assert len(operations) == len(rows["attempts"]) == 2
    assert all(att.step_id == "compute" for att in rows["attempts"])
    assert [att.status for att in rows["attempts"]] == ["failed", "succeeded"]
    assert [att.plan_revision for att in rows["attempts"]] == [1, 1]

    # The corrected program is a NEW source version whose parent is the one it
    # replaced - both read back as the product's own rows.
    sources = rows["sources"]
    assert [src.version for src in sources] == [1, 2]
    assert [src.step_id for src in sources] == ["compute", "compute"]
    assert sources[1].parent_source_id == sources[0].id
    assert sources[0].source_sha256 != sources[1].source_sha256
    assert {str(src.originating_operation_id) for src in sources} == {
        str(op.id) for op in operations
    }

    # The failed attempt's PUBLISHED report bytes, read back over the wire: the
    # typed failure the product diagnosed from its own execution.
    failed = operations[0]
    report = FailedPythonReportV1.model_validate_json(failed.result_json)
    assert hashlib.sha256(failed.result_json.encode("utf-8")).hexdigest() == failed.result_digest
    assert report.outcome == "python_exception"
    assert report.error_code == "python_exception"
    assert report.exception_type == "KeyError"
    assert report.exit_code not in (None, 0)
    assert report.attempt == 1 and report.step_id == "compute"
    assert report.diagnostic_artifact_id is not None

    # The retained diagnostic report: the stored bytes rehash to the digest the
    # attempt carried, and the stored body carries the same exception.
    with scope.sessions() as db:
        diagnostic = db.get(Artifact, report.diagnostic_artifact_id)
    assert diagnostic is not None and diagnostic.status == "ready"
    diagnostic_bytes = (journey.store.root / diagnostic.relative_storage_key).read_bytes()
    assert hashlib.sha256(diagnostic_bytes).hexdigest() == diagnostic.sha256
    assert diagnostic.sha256 == rows["attempts"][0].diagnostic_digest
    body = json.loads(diagnostic_bytes)
    assert body["diagnostics"]["exception_type"] == "KeyError"
    assert "salary" in json.dumps(body)

    # The verified mean and the reviewed chart are the stored bytes the criteria
    # decoded: result.json says 35.0 and chart.png is a real PNG at the
    # reviewed dimensions.
    succeeded = operations[1]
    assert succeeded.error_code is None
    assert hashlib.sha256(succeeded.result_json.encode("utf-8")).hexdigest() == succeeded.result_digest
    with scope.sessions() as db:
        published = {
            artifact.display_name: artifact
            for artifact in db.query(Artifact).filter(
                Artifact.originating_operation_id == succeeded.id
            ).all()
        }
    assert {"result.json", "chart.png"} <= set(published), (
        "both reviewed outputs landed beside the step's own source capture"
    )
    assert sources[1].source_sha256 == hashlib.sha256(
        _GOOD_KEY_SOURCE.encode("utf-8")
    ).hexdigest(), "the corrected program is the stored source version's own bytes"
    assert json.loads((journey.store.root / published["result.json"].relative_storage_key).read_bytes()) == {
        "mean": _EXPECTED_MEAN
    }
    chart_bytes = (journey.store.root / published["chart.png"].relative_storage_key).read_bytes()
    width, height = _decoded_png_dimensions(chart_bytes)
    assert width >= 2 and height >= 2

    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert any("35.0" in content for content in assistant_msgs), (
        "synthesize_answer grounded the final answer in the verified evidence"
    )
    assert journey.script_consumed == 6
    assert journey.live_factory_calls == [], "nothing fell back to a live provider"

    _checkpoints_survive_worker_replacement(journey, scope, conversation_id)


def test_pg_zero_exit_wrong_result_repairs_same_step(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """G3 on the owned schema: a zero-exit program that computes the WRONG
    value under the reviewed key stays unverified, and the product repairs the
    same logical step to a value that lands verified. The ledger shows TWO
    succeeded operations and the wrong bytes stay readable beside the right
    ones - the verdict came from the stored product bytes, not from an exit code.
    """
    scope = guarded_lane
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(required_keys=["mean"]),
        _python_tool_call_response("call-w1", _WRONG_RESULT_SOURCE),
        _stop_text_entry(
            json.dumps({"action": "repair", "reason": "result.json has no top-level mean key"}),
            contains=["Stage: assess next step outcome"],
        ),
        _python_tool_call_response("call-w2", _GOOD_RESULT_SOURCE),
        _stop_text_entry(
            "The verified mean wage is 35.0.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conversation_id = _journey(scope, monkeypatch, client, authorized_client, tmp_path, responses)

    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _ledger(scope, conversation_id)
    task = rows["task"]
    assert task is not None
    assert task.status == "completed", (
        f"blocked message: {[m.content for m in rows['messages'] if m.role == 'assistant']}"
    )
    assert json.loads(task.verified_steps_json) == ["compute"]

    operations = rows["operations"]
    assert len(operations) == 2
    assert [op.status for op in operations] == ["succeeded", "succeeded"], (
        "both attempts exited cleanly; the WRONG value left the step unverified"
    )
    assert len(rows["attempts"]) == 2
    assert all(att.step_id == "compute" for att in rows["attempts"])
    assert [att.status for att in rows["attempts"]] == ["succeeded", "succeeded"]
    assert rows["exhaustion_events"] == [], "a repair that lands verifies never exhausts"

    sources = rows["sources"]
    assert [src.version for src in sources] == [1, 2]
    assert sources[1].parent_source_id == sources[0].id

    # The two published result.json artifacts are distinct stored bytes: the
    # wrong envelope stays readable, and the verified one says 35.0.
    published = {}
    for operation in operations:
        with scope.sessions() as db:
            artifact = db.query(Artifact).filter(
                Artifact.originating_operation_id == operation.id,
                Artifact.display_name == "result.json",
            ).one()
        published_bytes = (journey.store.root / artifact.relative_storage_key).read_bytes()
        assert hashlib.sha256(published_bytes).hexdigest() == artifact.sha256
        published[str(operation.id)] = json.loads(published_bytes)
    assert published[str(operations[0].id)] == {"stats": {"mean": _EXPECTED_MEAN}}
    assert published[str(operations[1].id)] == {"mean": _EXPECTED_MEAN}

    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert any("35.0" in content for content in assistant_msgs)
    assert journey.script_consumed == 6
    assert journey.live_factory_calls == []

    _checkpoints_survive_worker_replacement(journey, scope, conversation_id)


def test_pg_three_distinct_failures_emit_one_exhaustion_event(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """G3 on the owned schema: three DISTINCT failures reach the default per-step
    ceiling - the product dispatches no fourth attempt and publishes exactly ONE
    ``task.repair_exhausted`` event, leaving the step unverified. Each of the
    three published failure reports is readable as its own typed envelope with
    its own retained diagnostic, and each corrected program is its own source
    version in one ancestry chain.
    """
    scope = guarded_lane
    responses = [
        _interpret_task_response(),
        _single_python_plan_response(),
        _python_tool_call_response("call-t1", _fail_key("k1")),
        _stop_text_entry(
            json.dumps({"diagnosis": "KeyError k1", "corrected_approach": "try k2"}),
        ),
        _python_tool_call_response("call-t2", _fail_key("k2")),
        _stop_text_entry(
            json.dumps({"diagnosis": "KeyError k2", "corrected_approach": "try k3"}),
        ),
        _python_tool_call_response("call-t3", _fail_key("k3")),
        # Must NEVER reach attempt 4
        _python_tool_call_response("call-t4", _fail_key("k4")),
    ]
    journey, conversation_id = _journey(scope, monkeypatch, client, authorized_client, tmp_path, responses)

    assert journey.submit("Compute the mean wage into result.json")["status_code"] == 202
    assert journey.drain() == [True]

    rows = _ledger(scope, conversation_id)
    assert len(rows["operations"]) == 3
    assert [op.status for op in rows["operations"]] == ["failed", "failed", "failed"]
    assert len(rows["attempts"]) == 3
    assert [att.ordinal for att in rows["attempts"]] == [1, 2, 3]
    assert all(att.step_id == "compute" and att.status == "failed" for att in rows["attempts"])
    assert len(rows["sources"]) == 3
    assert [src.version for src in rows["sources"]] == [1, 2, 3]
    assert rows["sources"][1].parent_source_id == rows["sources"][0].id
    assert rows["sources"][2].parent_source_id == rows["sources"][1].id

    task = rows["task"]
    assert task is not None
    assert json.loads(task.verified_steps_json) == [], "the ceiling left the step unverified"

    # Exactly one exhaustion moment, and every attempt's own published report.
    assert len(rows["exhaustion_events"]) == 1
    for attempt, operation in zip(rows["attempts"], rows["operations"]):
        report = FailedPythonReportV1.model_validate_json(operation.result_json)
        assert report.outcome == "python_exception"
        assert report.exception_type == "KeyError"
        assert report.attempt == attempt.ordinal
        assert report.diagnostic_artifact_id is not None
        assert report.diagnostic_digest == attempt.diagnostic_digest
        with scope.sessions() as db:
            diagnostic = db.get(Artifact, report.diagnostic_artifact_id)
        assert diagnostic is not None
        stored = (journey.store.root / diagnostic.relative_storage_key).read_bytes()
        assert hashlib.sha256(stored).hexdigest() == diagnostic.sha256

    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert assistant_msgs and "compute" in assistant_msgs[-1]
    assert journey.script_consumed == 7, "the fourth dispatch was never asked for"
    assert journey.live_factory_calls == []

    _checkpoints_survive_worker_replacement(journey, scope, conversation_id)


def test_pg_discovery_revises_plan_and_synthesizes_answer(
    guarded_lane, client, authorized_client, monkeypatch, tmp_path
):
    """J02 (PG leg): the product discovers exact data with a workspace-read step,
    then ``assess_next`` AUTOMATICALLY re-plans at ``revision=2`` to add a
    compute step, keeps the unaffected Step 1 verified, binds the discovered
    artifact and executes ``python_execute``, verifies independently, and
    ``synthesize_answer`` grounds the answer in the persisted evidence. Two
    durable plan revisions read back - the re-plan is a row the product wrote.
    """
    scope = guarded_lane
    read_plan = {
        "expects": {"contains": ["Stage: draft the executable plan"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "plan": {
                            "goal": "Read the saved wages.csv and compute the mean wage",
                            "summary": "A workspace read discovers the wages data first",
                            "constraints": [],
                            "milestones": [
                                {
                                    "id": "m1",
                                    "title": "Read wages",
                                    "phase": "explore",
                                    "status": "active",
                                },
                                {
                                    "id": "m2",
                                    "title": "Compute mean wage",
                                    "phase": "act",
                                    "status": "pending",
                                },
                            ],
                            "steps": [
                                {
                                    "id": "read",
                                    "title": "Read the saved wages.csv",
                                    "milestone_id": "m1",
                                    "intent": "discover the wages data in the workspace",
                                    "capability": "workspace_read_file",
                                    "input_names": ["wages.csv"],
                                    "output_aliases": ["workspace-read.json"],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "read-keys",
                                            "kind": "required_keys",
                                            "required": True,
                                            "keys": [
                                                "workspace_id",
                                                "artifact_id",
                                                "size_bytes",
                                                "content",
                                            ],
                                            "output_alias": "workspace-read.json",
                                        }
                                    ],
                                },
                                {
                                    "id": "compute",
                                    "title": "Compute the mean wage into result.json",
                                    "milestone_id": "m2",
                                    "capability": "python_execute",
                                    "profile_id": "standard",
                                    "output_aliases": ["result.json"],
                                    "dependencies": ["read"],
                                    "input_selectors": [
                                        {"step_id": "read", "alias": "workspace-read.json"}
                                    ],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "compute-partial",
                                            "kind": "required_keys",
                                            "required": True,
                                            "keys": ["interim"],
                                            "output_alias": "result.json",
                                        }
                                    ],
                                },
                            ],
                        }
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }
    revised_plan = {
        "expects": {"contains": ["Stage: draft the executable plan"]},
        "answer": {
            "parts": [
                json.dumps(
                    {
                        "plan": {
                            "goal": "Read the saved wages.csv and compute the mean wage",
                            "summary": "A workspace read discovers the wages data first",
                            "constraints": [],
                            "milestones": [
                                {
                                    "id": "m1",
                                    "title": "Read wages",
                                    "phase": "explore",
                                    "status": "active",
                                },
                                {
                                    "id": "m2",
                                    "title": "Compute mean wage",
                                    "phase": "act",
                                    "status": "pending",
                                },
                            ],
                            "steps": [
                                {
                                    "id": "read",
                                    "title": "Read the saved wages.csv",
                                    "milestone_id": "m1",
                                    "intent": "discover the wages data in the workspace",
                                    "capability": "workspace_read_file",
                                    "input_names": ["wages.csv"],
                                    "output_aliases": ["workspace-read.json"],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "read-keys",
                                            "kind": "required_keys",
                                            "required": True,
                                            "keys": [
                                                "workspace_id",
                                                "artifact_id",
                                                "size_bytes",
                                                "content",
                                            ],
                                            "output_alias": "workspace-read.json",
                                        }
                                    ],
                                },
                                {
                                    "id": "compute",
                                    "title": "Compute the mean wage into result.json",
                                    "milestone_id": "m2",
                                    "capability": "python_execute",
                                    "profile_id": "standard",
                                    "output_aliases": ["result.json"],
                                    "dependencies": ["read"],
                                    "input_selectors": [
                                        {"step_id": "read", "alias": "workspace-read.json"}
                                    ],
                                    "reviewed_checks": [
                                        {
                                            "criterion_id": "mean-wage",
                                            "kind": "required_keys",
                                            "required": True,
                                            "keys": ["mean"],
                                            "output_alias": "result.json",
                                        }
                                    ],
                                },
                            ],
                        }
                    }
                )
            ],
            "finish_reason": "stop",
        },
    }
    responses = [
        _interpret_task_response(
            "Read the saved wages.csv and compute the mean wage",
        ),
        read_plan,
        {
            "expects": {"tools_include": ["workspace_read_file"]},
            "answer": {
                "tool_call": {
                    "name": "workspace_read_file",
                    "arguments": {"artifact_id": "@upload:0", "max_bytes": 4096},
                },
                "finish_reason": "tool_calls",
            },
        },
        _stop_text_entry(
            json.dumps(
                {
                    "action": "revise",
                    "reason": "the read discovered wages; add a compute step over them",
                }
            ),
            contains=["Stage: assess next step outcome"],
        ),
        revised_plan,
        _python_tool_call_response("call-j2", _GOOD_RESULT_SOURCE),
        _stop_text_entry(
            "The verified read and compute published result.json with mean wage 35.0.",
            contains=["Stage: synthesize final verified answer"],
        ),
    ]
    journey, conversation_id = _journey(
        scope,
        monkeypatch,
        client,
        authorized_client,
        tmp_path,
        responses,
        pinned_episode=True,
    )
    journey.enable_workspace()

    assert journey.submit("Read the saved wages.csv and compute the mean wage")[
        "status_code"
    ] == 202
    assert journey.drain() == [True]

    rows = _ledger(scope, conversation_id)
    task = rows["task"]
    assert task is not None
    assert task.status == "completed", (
        f"blocked message: {[m.content for m in rows['messages'] if m.role == 'assistant']}"
    )

    # The product re-planned: two durable plan revisions, the current one is 2,
    # and each stored row is a canonical TaskPlanV2 the verifier can read.
    assert task.current_revision == 2
    assert [row.revision for row in rows["plan_rows"]] == [1, 2]
    for row in rows["plan_rows"]:
        plan = parse_canonical_plan(row.plan_json)
        assert plan.schema_version == 3
        assert plan.revision == row.revision
        assert [step.id for step in plan.steps] == ["read", "compute"]
    assert (
        rows["plan_rows"][1].digest
        == hashlib.sha256(rows["plan_rows"][1].plan_json.encode("utf-8")).hexdigest()
    )

    # The unaffected Step 1 stays verified across the re-plan, and Step 2
    # verifies independently - both land in the persisted verified set.
    assert set(json.loads(task.verified_steps_json)) == {"read", "compute"}

    # One attempt per logical step across the two revisions, each charged to the
    # revision that dispatched it.
    charges = {att.step_id: att.plan_revision for att in rows["attempts"]}
    assert charges == {"read": 1, "compute": 2}, f"attempt charges: {charges}"
    assert all(att.status == "succeeded" for att in rows["attempts"])
    assert len(rows["operations"]) == 2

    # The compute step's published product is the stored bytes the criterion
    # bounded: the mean of the wages the read step discovered.
    with scope.sessions() as db:
        published = db.query(Artifact).filter(
            Artifact.originating_operation_id == rows["operations"][1].id,
            Artifact.display_name == "result.json",
        ).one()
    assert json.loads((journey.store.root / published.relative_storage_key).read_bytes()) == {
        "mean": _EXPECTED_MEAN
    }

    assistant_msgs = [m.content for m in rows["messages"] if m.role == "assistant"]
    assert len(assistant_msgs) == 1
    assert "35.0" in assistant_msgs[0]
    assert journey.script_consumed == 7
    assert journey.live_factory_calls == []

    _checkpoints_survive_worker_replacement(journey, scope, conversation_id)
