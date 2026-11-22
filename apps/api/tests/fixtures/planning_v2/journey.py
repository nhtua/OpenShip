# Task 19E journey fixture: connected credential-free planning journeys.
#
# Every leg enters through a maintained door - the compiled conversation and
# task graphs, the maintained model runner with a static script installed at
# the provider registry edge, the publication chains and the owner doors.
# Only external transport (model SDK, sandbox wire) is synthetic; setup
# creates accounts and input bytes only - never operation results,
# checkpoint receipts, grants or verified statuses.  # rayloc:ignore
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from src.openship.capabilities.contracts import (
    AuthorizationContext,
    PublishedToolResult,
    canonical_digest,
)
from src.openship.chat.models import Message
from src.openship.config import settings
from src.openship.execution.admission import admit_operation
from src.openship.execution.models import ToolAttempt, ToolOperation
from src.openship.execution.python_publication import (
    publish_python_report,
    stage_python_diagnostic,
)
from src.openship.runs.conversation_graph import build_conversation_graph
from src.openship.runs.models import Run
from src.openship.runs.task_graph import build_task_graph
from src.openship.sandboxes.reports import PythonProcessObservationV1
from src.openship.sandboxes.source_versions import capture_source_version
from tests.conftest import TestSessionLocal, configure_profiles
from tests.conftest import profile_spec as _profile_spec
from tests.fixtures.planning_v2 import sources as fixture_sources
from tests.fixtures.planning_v2 import stages as fixture_stages
from tests.fixtures.planning_v2.model_transport import (
    StrictScriptTransport,
    install_static_model,
    load_script,
)
from tests.sandboxes.test_tool import REQUIREMENTS
from tests.test_conversation_graph import FakeClients, _runtime_factory
from tests.test_conversation_graph import _input as _graph_input
from tests.test_python_repair_loop_v6 import _widen_v6_loop_limits
from tests.test_task_allowances_v6 import (
    _lane_invocation,
    _lane_state,
    _v6_dispatch_lane,
    _v6_ledger,
)
from tests.test_task_verification_v6 import _publish, _store

#: The synthetic credential binding this installation declares. Not a real
#: deployment or key: fixture sentinel only.  # rayloc:ignore
_PROFILE_SPEC = _profile_spec("fixture-profile")
_PROFILE_SPEC["capabilities"]["tool_calls"] = True

#: The canned reply the maintained conversation clients door answers with.
PLAN_CONFIRMED_REPLY = "plan confirmed, executing"
CONVERSATION_REPLY = "the thread is acknowledged"


class _ScenarioGateway:
    """The scenario's sandbox leg through the maintained publication chains.

    The wire (listing, stderr, exit) is the synthetic sandbox response; the
    admission, immutable-source capture, diagnostic staging and typed
    report publication are the maintained chains, and the returned result is
    validated by the dispatch node like any real gateway result.
    """

    def __init__(self, *, lane, store, published: dict, legs):
        self.lane = lane
        self.store = store
        self.published = published
        self.legs = tuple(legs)
        self.attempt = 0
        self.source_ids: list = []

    async def execute_tool(self, **request):
        return await self._leg(request)

    async def _leg(self, request):
        attempt = self.legs[min(self.attempt, len(self.legs) - 1)]
        self.attempt += 1
        authority = AuthorizationContext(
            principal_id=self.lane["user_id"],
            project_id=self.lane["project_id"],
            conversation_id=self.lane["conversation_id"],
            action="execute_tool",
            target_id=str(self.lane["run_id"]),
        )
        context = _leg_context(self.store)
        with TestSessionLocal() as db:
            operation = admit_operation(
                db,
                request["claim"],
                authority,
                request["logical_call_id"],
                request["ref"],
                request["arguments"],
                request["inputs"],
                request.get("task_step_context"),
            )
            operation.status = "running"
            db.add(
                ToolAttempt(
                    operation_id=operation.id,
                    ordinal=1,
                    fence=request["claim"].fence,
                    dispatch_started_at=datetime.now(UTC),
                    request_digest=operation.arguments_digest,
                    outcome="started",
                )
            )
            operation_id = operation.id
            db.commit()

        source_ref = capture_source_version(
            context,
            self.lane["claim"],
            operation_id=operation_id,
            task_id=self.lane["task_id"],
            step_id=request["task_step_context"]["step_id"],
            source=attempt["program"],
            parent_source_id=self.source_ids[-1] if self.source_ids else None,
            reason_digest=hashlib.sha256(
                f"attempt-{self.attempt}".encode()
            ).hexdigest(),
        )
        self.source_ids.append(
            uuid.UUID(str(source_ref.source_id))
            if source_ref.source_id is not None
            else None
        )

        exit_code, stderr, findings = _wire_findings(
            attempt["stream"], request["arguments"].get("output_media", {})
        )
        observation = PythonProcessObservationV1(
            completion_observed=exit_code is not None,
            dispatch_possible=True,
            exit_code=exit_code,
            stderr=stderr,
            output_findings=tuple(findings),
        )
        with TestSessionLocal() as db:
            run = db.get(Run, self.lane["run_id"])
            operation = db.get(ToolOperation, operation_id)
            inputs = _publish(
                db,
                self.store,
                run,
                operation,
                name="observations.csv",
                media_type="text/plain",
                data=fixture_stages.OBSERVATION_CSV_BYTES,
            )
            rows = [inputs]
            identities = {"inputs": (inputs.id, inputs.sha256)}
            if attempt["averages_bytes"] is not None:
                averages = _publish(
                    db,
                    self.store,
                    run,
                    operation,
                    name="averages.json",
                    media_type="application/json",
                    data=attempt["averages_bytes"],
                )
                rows.append(averages)
                identities["averages"] = (averages.id, averages.sha256)
            if attempt["chart_bytes"] is not None:
                chart = _publish(
                    db,
                    self.store,
                    run,
                    operation,
                    name=fixture_stages.CHART_NAME,
                    media_type="image/png",
                    data=attempt["chart_bytes"],
                )
                rows.append(chart)
                identities[fixture_stages.CHART_NAME] = (chart.id, chart.sha256)
            self.published.update(identities)

            if exit_code != 0 or findings:
                # A settled failure publishes through the maintained chain:
                # stage the diagnostic, then the typed report commits the
                # failed attempt and settles its charges in its own
                # transaction.
                db.commit()
                stage_python_diagnostic(
                    context, self.lane["claim"], operation_id, observation, source_ref
                )
                with TestSessionLocal() as db:
                    failure = publish_python_report(
                        db,
                        claim=self.lane["claim"],
                        operation_id=operation_id,
                        observation=observation,
                        source=source_ref,
                    )
                    db.commit()
                return failure

            result = {"exit_code": 0, "outputs": [], "stdout": "scenario result"}
            operation.status = "succeeded"
            operation.result_json = json.dumps(result)
            operation.result_digest = canonical_digest(result)
            operation.output_artifact_ids = json.dumps([str(row.id) for row in rows])
            db.commit()
        return PublishedToolResult(
            operation_id=operation_id,
            status="succeeded",
            result=result,
        )


def _leg_context(store) -> object:
    from types import SimpleNamespace

    return SimpleNamespace(session_factory=TestSessionLocal, artifact_store=store)


def _wire_findings(stream: bytes, output_media: dict) -> tuple:
    exit_code = None
    stderr_parts: list = []
    listed: list = []
    for line in stream.decode("utf-8").splitlines():
        event = json.loads(line)
        if event.get("type") == "execution_complete":
            exit_code = event["exit_code"]
        elif event.get("type") == "stderr":
            stderr_parts.append(str(event.get("text") or ""))
        elif event.get("type") == "listing":
            listed = [
                str(entry.get("path"))
                for entry in event.get("entries", [])
                if isinstance(entry, dict)
            ]
    expected = dict(output_media)
    listed_set = {path for path in listed if path is not None}
    findings = [f"missing:{expected[path]}" for path in sorted(set(expected) - listed_set)]
    findings += ["unexpected output file"] * len(listed_set - set(expected))
    if exit_code != 0:
        # The observation contract reports output findings for zero-exit
        # runs only; a failed process carries its stderr diagnostic instead.
        findings = []
    return exit_code, "".join(stderr_parts), findings


def _scenario_legs(scenario: str) -> tuple[dict, ...]:
    stage = fixture_stages
    src = fixture_sources
    chart_leg = {
        "program": src.CHART_PROGRAM.encode(),
        "stream": stage.CHART_STREAM_BYTES,
        "averages_bytes": stage.AVERAGES_OK_BYTES,
        "chart_bytes": stage.CHART_BYTES,
    }
    keyerror_leg = {
        "program": src.KEYERROR_PROGRAM.encode(),
        "stream": stage.KEY_ERROR_STREAM_BYTES,
        "averages_bytes": None,
        "chart_bytes": None,
    }
    keyerror_v2_leg = {
        "program": src.KEYERROR_V2_PROGRAM.encode(),
        "stream": stage.KEY_ERROR_STREAM_BYTES,
        "averages_bytes": None,
        "chart_bytes": None,
    }
    wrong_mean_leg = {
        "program": src.WRONG_MEAN_PROGRAM.encode(),
        "stream": stage.WRONG_MEAN_STREAM_BYTES,
        "averages_bytes": src.WRONG_MEAN_CLAIM_BYTES,
        "chart_bytes": None,
    }
    wrong_mean_v2_leg = {
        "program": src.WRONG_MEAN_V2_PROGRAM.encode(),
        "stream": stage.WRONG_MEAN_STREAM_BYTES,
        "averages_bytes": src.WRONG_MEAN_V2_CLAIM_BYTES,
        "chart_bytes": None,
    }
    tables = {
        "discuss-repair-restart": (keyerror_leg, chart_leg),
        "refusal-wrong-mean": (wrong_mean_leg, wrong_mean_v2_leg),
        "refusal-no-escalation": (keyerror_leg, keyerror_v2_leg),
        "refusal-loop-ceiling": (keyerror_leg, keyerror_v2_leg),
        "refusal-two-tasks": (chart_leg,),
        "refusal-two-episodes": (chart_leg,),
        "refusal-overflow": (),
        "refusal-typed-yes": (),
        "refusal-manual-import": (),
    }
    if scenario not in tables:
        raise AssertionError(f"no scenario leg table for {scenario!r}")
    return tables[scenario]


class PlanningJourney:
    """One connected credential-free journey over the maintained doors."""

    def __init__(
        self,
        monkeypatch,
        tmp_path,
        *,
        scenario: str,
        cycle_total_attempts: int = 2,
        widen_loop_limits: bool = False,
        episode_limits: dict | None = None,
    ):
        monkeypatch.setattr(
            settings, "planning_v2_total_attempts_per_cycle", cycle_total_attempts
        )
        monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
        monkeypatch.setattr(settings, "sandbox_profile_id", REQUIREMENTS.profile_id)
        monkeypatch.setattr(
            settings, "sandbox_dependency_identity", REQUIREMENTS.dependency_identity
        )
        configure_profiles(monkeypatch, [_PROFILE_SPEC], "fixture-profile")
        #: synthetic credential binding; a sentinel value, never a real key
        monkeypatch.setenv("FIXTURE_KEY", "sentinel-credential-value")  # rayloc:ignore
        self.store = _store(monkeypatch, tmp_path)
        self.lane = _v6_dispatch_lane(
            monkeypatch,
            cycle_total_attempts=cycle_total_attempts,
            episode_limits=episode_limits,
        )
        if widen_loop_limits:
            _widen_v6_loop_limits(self.lane)
        self.script = load_script(scenario)
        self.transport = StrictScriptTransport(
            self.script, record_path=tmp_path / "model-transport-calls.jsonl"
        )
        self.poison_factory_calls: list = []
        install_static_model(
            monkeypatch, self.transport, factory_calls=self.poison_factory_calls
        )
        self.published: dict = {}
        self.gateway = _ScenarioGateway(
            lane=self.lane,
            store=self.store,
            published=self.published,
            legs=_scenario_legs(scenario),
        )
        self.graph = build_task_graph(
            InMemorySaver(),
            gateway_factory=lambda: self.gateway,
            invocation_factory=lambda _state: _lane_invocation(self.lane),
        )
        self.state = _lane_state(self.lane)
        self.thread_id = str(uuid.uuid4())
        self.graph_config = {"configurable": {"thread_id": self.thread_id}}
        self.conversation_graph = None
        self.conversation_clients: FakeClients | None = None

    def submit(self, text: str) -> uuid.UUID:
        with TestSessionLocal() as db:
            message = Message(conversation_id=self.conversation_id, role="user", content=text)
            db.add(message)
            db.flush()
            db.commit()
        self.intent_text = text
        return self.lane["run_id"]

    def answer(self, command: str) -> dict:
        """One ordinary chat reply through the maintained clients door."""
        self._ensure_conversation_graph(reply=command)
        return self._invoke_conversation(self._conversation_payload(command))

    def run_until_parked(self, request_id: str) -> dict:
        self._ensure_conversation_graph()
        payload = self._conversation_payload("confirm the plan?")
        payload["committed_request"] = {"request_id": request_id}
        return self._invoke_conversation(payload)

    def resume(self, resume_value: dict) -> dict:
        return self._invoke_conversation(Command(resume=resume_value))

    def restart_worker(self) -> dict:
        """A fresh worker on the durable thread: committed effects replay."""
        return self.graph.invoke(dict(self.state), config=self.graph_config, durability="sync")

    def effect_counts(self) -> dict:
        with TestSessionLocal() as db:
            ledger = _v6_ledger(db, self.task_id, run_id=self.run_id)
        consumed = {
            dimension: amount
            for dimension, amount in ledger["consumed"].items()
            if dimension != "active_ms"
        }
        return {
            "model_turns": consumed.get("model_turns", 0),
            "tool_calls": consumed.get("tool_calls", 0),
            "transport_requests": self.transport.requests,
        }

    def session_owner_run_is_none(self) -> bool:
        with TestSessionLocal() as db:
            from src.openship.runs.sessions.models import ConversationSession

            return db.get(ConversationSession, self.session_id).owner_run_id is None

    def _ensure_conversation_graph(self, reply: str | None = None):
        if self.conversation_graph is not None:
            return
        answers = [PLAN_CONFIRMED_REPLY, CONVERSATION_REPLY]
        if reply is not None:
            answers.insert(0, reply)
        clients = FakeClients(iter(answers))
        self.conversation_clients = clients
        self.conversation_graph = build_conversation_graph(
            InMemorySaver(),
            runtime_factory=_runtime_factory(clients),
        )

    def _conversation_payload(self, content: str) -> dict:
        return {"new_input": _graph_input(content, 0)}

    def _invoke_conversation(self, payload) -> dict:
        return self.conversation_graph.invoke(
            payload, config=self.graph_config, durability="sync"
        )

    @property
    def run_id(self):
        return self.lane["run_id"]

    @property
    def session_id(self):
        return self.lane["session_id"]

    @property
    def conversation_id(self):
        return self.lane["conversation_id"]

    @property
    def user_id(self):
        return self.lane["user_id"]

    @property
    def project_id(self):
        return self.lane["project_id"]

    @property
    def task_id(self):
        return self.lane["task_id"]

    @property
    def python_ref(self):
        return self.lane["python_ref"]

    @property
    def claim(self):
        return self.lane["claim"]
