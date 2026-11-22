# Task 19E journey fixture: credential-free planning journeys over the
# maintained machinery. Every leg enters through a maintained door - the
# compiled conversation/task graphs, the maintained model runner with a static
# pre-generated script installed at the provider registry edge, and the
# maintained ``ToolGateway`` publication chains (admission, the running
# transition, immutable source capture, staging and the typed publications -
# success via ``publish_python_result``, failure via ``stage_python_diagnostic``
# + ``publish_python_report``). Only the two external edges are synthetic: the
# model SDK transport and the sandbox HTTP wire (httpx MockTransport speaking
# the exact client routes). Setup creates accounts and input bytes only -
# never operation results, checkpoint receipts, grants or verified statuses.
# The fixture lane seeding follows the accepted allowances pattern (the lane a
# restarted worker reads back); the journey drives admission, execution and
# publication through the doors itself.  # rayloc:ignore
from __future__ import annotations

import uuid

import httpx
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from src.openship.capabilities.contracts import (
    AuthorizationContext,
    ToolInvocationContext,
)
from src.openship.config import settings
from src.openship.execution.gateway import ToolGateway
from src.openship.runs.conversation_graph import build_conversation_graph
from src.openship.runs.task_graph import build_task_graph
from src.openship.runs.tasks.state import save_plan
from src.openship.runs.worker import Worker
from src.openship.sandboxes.profiles import runtime_catalog
from tests.conftest import TestSessionLocal, configure_profiles
from tests.conftest import profile_spec as _profile_spec
from tests.fixtures.planning_v2 import sources as fixture_sources
from tests.fixtures.planning_v2 import stages as fixture_stages
from tests.fixtures.planning_v2.model_transport import (
    StrictScriptTransport,
    install_static_model,
    load_script,
)
from tests.sandboxes.test_tool import REQUIREMENTS, Provider, enable_sandbox
from tests.test_conversation_graph import FakeClients, _runtime_factory
from tests.test_conversation_graph import _input as _graph_input
from tests.test_task_allowances_v6 import (
    _lane_invocation,
    _lane_state,
    _v6_dispatch_lane,
    _v6_ledger,
)
from tests.test_task_verification_v6 import _store

#: The synthetic credential binding this installation declares. Not a real
#: deployment or key: fixture sentinel only.  # rayloc:ignore
_PROFILE_SPEC = _profile_spec("fixture-profile")
_PROFILE_SPEC["capabilities"]["tool_calls"] = True
#: this installation declares a four-reservation run budget: the journey's
#: three tool-carrying model legs each stay admitted while one further
#: request can still be reserved (the runner's retry budget above it stays
#: bounded by the same declaration).
_PROFILE_SPEC["limits"] = {"max_attempts": 4}

#: The canned reply the maintained conversation clients door answers with.
PLAN_CONFIRMED_REPLY = "plan confirmed, executing"
CONVERSATION_REPLY = "the thread is acknowledged"


class _ScenarioWire(Provider):
    """The sandbox wire under the maintained gateway: the HTTP edge only.

    ``command_response``/``listing``/``download`` answer from the scenario's
    pre-generated leg table; admission, the running transition, the immutable
    source capture, staging and the typed publication chains - success via
    ``publish_python_result`` and failure via ``stage_python_diagnostic`` +
    ``publish_python_report`` - are the maintained gateway's own chain
    (``src/openship/execution/gateway.py``), never this wire's. Uploads are
    recorded so a consuming leg's input bytes are observable at this edge.
    """

    def __init__(self, legs):
        Provider.__init__(self)
        self.legs = tuple(legs)
        self.uploads: list = []
        self._leg = None

    def _leg_for(self, dispatch_index: int) -> dict:
        return self.legs[min(dispatch_index, len(self.legs) - 1)]

    def command_response(self, body):
        self._leg = self._leg_for(len(self.commands) - 1)
        return httpx.Response(200, content=self._leg["stream"])

    def on_command(self, body):
        Provider.on_command(self, body)

    def listing(self, outputs_dir):
        leg = self._leg
        entries = [
            {
                "path": f"{outputs_dir}/{name}",
                "size": len(data),
                "type": "file",
            }
            for name, _media, data in leg["outputs"]
        ]
        entries += [
            {"path": f"{outputs_dir}/{name}", "size": 2, "type": "file"}
            for name in leg["extras"]
        ]
        return entries

    def download(self, path):
        for name, _media, data in self._leg["outputs"]:
            if path.endswith(name):
                return data
        return b"xx"

    def route(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/files/upload"):
            self.uploads.append(request.content)
        return Provider.route(self, request)

    def install(self, monkeypatch) -> None:
        Provider.install(self, monkeypatch)


def _leg_table(scenario: str) -> tuple[dict, ...]:
    stage = fixture_stages
    src = fixture_sources
    chart_outputs = (
        ("averages.json", "application/json", stage.AVERAGES_OK_BYTES),
        ("chart.png", "image/png", stage.CHART_BYTES),
    )
    chart_leg = {
        "program": src.CHART_PROGRAM,
        "stream": stage.OK_STREAM_BYTES,
        "outputs": chart_outputs,
        "extras": (),
    }
    consumer_leg = {
        "program": src.CONSUMER_PROGRAM,
        "stream": stage.OK_STREAM_BYTES,
        "outputs": (),
        "extras": (),
    }
    keyerror_leg = {
        "program": src.KEYERROR_PROGRAM,
        "stream": stage.KEY_ERROR_STREAM_BYTES,
        "outputs": (),
        "extras": (),
    }
    keyerror_v2_leg = {
        "program": src.KEYERROR_V2_PROGRAM,
        "stream": stage.KEY_ERROR_STREAM_BYTES,
        "outputs": (),
        "extras": (),
    }
    wrong_mean_leg = {
        "program": src.WRONG_MEAN_PROGRAM,
        "stream": stage.OK_STREAM_BYTES,
        "outputs": (("averages.json", "application/json", src.WRONG_MEAN_CLAIM_BYTES),),
        "extras": ("stale-claim.json",),
    }
    wrong_mean_v2_leg = {
        "program": src.WRONG_MEAN_V2_PROGRAM,
        "stream": stage.OK_STREAM_BYTES,
        "outputs": (
            ("averages.json", "application/json", src.WRONG_MEAN_V2_CLAIM_BYTES),
        ),
        "extras": ("stale-claim.json",),
    }
    tables = {
        "discuss-repair-restart": (keyerror_leg, chart_leg),
        "refusal-wrong-mean": (wrong_mean_leg, wrong_mean_v2_leg),
        "refusal-no-escalation": (keyerror_leg, keyerror_v2_leg),
        "refusal-loop-ceiling": (keyerror_leg, keyerror_v2_leg),
        "refusal-two-tasks": (chart_leg, consumer_leg),
        "refusal-two-episodes": (chart_leg,),
        "refusal-overflow": (),
        "refusal-typed-yes": (),
        "refusal-manual-import": (),
    }
    if scenario not in tables:
        raise AssertionError(f"no scenario leg table for {scenario!r}")
    return tables[scenario]


class PlanningJourney:
    """One credential-free journey over the maintained doors."""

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
        configure_profiles(monkeypatch, [_PROFILE_SPEC], "fixture-profile")
        #: synthetic credential binding; a sentinel value, never a real key
        monkeypatch.setenv("FIXTURE_KEY", "sentinel-credential-value")  # rayloc:ignore
        self.store = _store(monkeypatch, tmp_path)
        # the sandbox edge the maintained gateway builds its client over:
        # profile opt-in first, then the lane pins its own endpoint and
        # capability so the python_execute dispatch reads this installation.
        enable_sandbox(monkeypatch, tmp_path)
        key_file = tmp_path / "sandbox-lane.key"
        key_file.write_bytes(b"lane-test-key\n")
        monkeypatch.setattr(settings, "sandbox_key_file", key_file)
        monkeypatch.setattr(settings, "sandbox_image", REQUIREMENTS.image)
        # this installation mounts a MANAGED deployment: the profile the
        # dispatches select is one of the managed catalog entries, so a fresh
        # Worker re-reading the mount sees the same qualified profile the
        # lane installed (the legacy single-profile default empties the mount,
        # which would make the restart boundary refuse for the wrong reason).
        monkeypatch.setattr(settings, "sandbox_profile_id", "standard")
        monkeypatch.setattr(
            settings,
            "sandbox_dependency_identity",
            REQUIREMENTS.dependency_identity,
        )
        self.lane = _v6_dispatch_lane(
            monkeypatch,
            cycle_total_attempts=cycle_total_attempts,
            episode_limits=episode_limits,
        )
        # the deployment ceiling this installation runs under: the read
        # capability the plan's first step names is enabled alongside python
        # here, before the run pinned its policy revision, so the read step
        # carries the same pinned-policy authority the python step does.
        monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute,workspace_read_file")
        # deployment sizing for this installation: a tool-carrying model
        # request is only admitted while one further request can still be
        # reserved, so the three-leg journey above runs under a four-reservation
        # cycle budget (the repair-cycle row itself still grants three step
        # attempts, which is what bounds the repair loop).
        monkeypatch.setattr(settings, "planning_v2_total_attempts_per_cycle", 4)
        # this installation's sandbox mount is the catalog the lane seed
        # installed; a fresh Worker re-reads the mount through the loader, so
        # pin that same mount to stay mounted instead of a second load of a
        # default file this fixture installation never wrote.
        mounted_catalog = runtime_catalog()
        monkeypatch.setattr(
            "src.openship.sandboxes.profiles.load_runtime_catalog",
            lambda _path=None: mounted_catalog,
        )
        # a v6 Python dispatch only runs on bytes the durable task binding
        # pins: the observations input lands through the store door, the run
        # re-pins its own snapshot with that selection and with the read
        # capability the plan's first step names, and the durable binding is
        # written at the step's dispatch by the maintained step-level selector
        # over the committed workspace-read origin - input bytes only, never
        # an operation outcome.
        self.input_ref = self._task_input_authority()
        self._save_plan_with_read_step()
        if widen_loop_limits:
            from tests.test_python_repair_loop_v6 import _widen_v6_loop_limits

            _widen_v6_loop_limits(self.lane)
        self.script = load_script(scenario)
        # the pre-generated script's tool legs name the lane's pinned input
        # artifact: the fixture composes the scripted call with the lane
        # identity; the maintained doors still resolve and authorize it.
        for entry in self.script:
            call = entry.get("answer", {}).get("tool_call")
            if call is None:
                continue
            if call.get("name") == "python_execute":
                call["arguments"]["input_ids"] = {"observations.csv": str(self.input_ref.id)}
            elif call.get("name") == "workspace_read_file":
                call["arguments"]["artifact_id"] = str(self.input_ref.id)
        self.transport = StrictScriptTransport(
            self.script, record_path=tmp_path / "model-transport-calls.jsonl"
        )
        self.poison_factory_calls: list = []
        install_static_model(
            monkeypatch,
            self.transport,
            poison_factory_calls=self.poison_factory_calls,
        )
        # the SDK client itself is poisoned in the same position: a real
        # provider attempt records and raises, so no fallback can pass
        def _poison_real_sdk_client(*args, **kwargs):
            self.poison_factory_calls.append("sdk-client")
            raise AssertionError(
                "the real model SDK client must never be built in a Task 19 lane"
            )

        monkeypatch.setattr(
            "src.openship.providers.openai.AsyncOpenAI", _poison_real_sdk_client
        )
        # observation-only spy: the maintained worker's chat turn records the
        # refusal code it sees at the conversation graph's error door, so a
        # restart case can pin the refusal without changing what is raised
        worker_refusals: list = []
        self.worker_refusals = worker_refusals
        from src.openship.runs.conversation_graph import ProviderError as _graph_errors

        class _RecordedGraphRefusal(_graph_errors):
            """observation-only: records the refusal code the worker sees"""

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                worker_refusals.append(str(self.code))

        monkeypatch.setattr(
            "src.openship.runs.conversation_graph.ProviderError",
            _RecordedGraphRefusal,
        )
        self.wire = _ScenarioWire(_leg_table(scenario))
        self.wire.install(monkeypatch)
        self.gateway = ToolGateway(TestSessionLocal)
        self.context = self._lane_context()
        self.saver = InMemorySaver()
        self.graph = build_task_graph(
            self.saver,
            gateway_factory=lambda: self.gateway,
            invocation_factory=lambda _state: self._invocation(),
        )
        self.state = _lane_state(self.lane)
        self.thread_id = str(self.lane["session_id"])
        self.graph_config = {"configurable": {"thread_id": self.thread_id}}
        self.conversation_graph = None
        self.conversation_clients: FakeClients | None = None
        self.intent_text: str | None = None

    def _lane_context(self) -> ToolInvocationContext:
        return ToolInvocationContext(
            authorization=AuthorizationContext(
                principal_id=self.lane["user_id"],
                project_id=self.lane["project_id"],
                conversation_id=self.lane["conversation_id"],
                action="execute_tool",
                target_id=str(self.lane["run_id"]),
            ),
            execution=self.lane["execution"],
            credential_resolver=lambda _name: None,
            artifact_store=self.store,
            session_factory=TestSessionLocal,
            claim=self.lane["claim"],
        )

    def _task_input_authority(self):
        """Set up the task input authority through the maintained doors.

        The observations bytes land as a real durable artifact via the store
        door (stage + publish) and the run re-pins its own snapshot with that
        selection plus the read capability the plan's first step names. The
        durable task binding is NOT written here: at the consuming step the
        maintained step-level selector writes it from the committed
        workspace-read origin (``bind_workspace_reads_for_step``), so this
        setup only creates input bytes and the run's own selection.
        """
        import hashlib
        import json
        import uuid

        from src.openship.artifacts.contracts import ArtifactRef
        from src.openship.artifacts.models import Artifact
        from src.openship.runs.models import Run
        from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6

        data = fixture_stages.OBSERVATION_CSV_BYTES
        artifact_id = uuid.uuid4()
        key = (
            f"projects/{self.lane['project_id']}/conversations/{self.lane['conversation_id']}"
            f"/artifacts/{artifact_id}/content"
        )
        expected = ArtifactRef(
            id=artifact_id,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            media_type="text/plain",
        )
        staged = self.store.stage(
            artifact_id,
            (data,),
            expected,
            project_id=self.lane["project_id"],
            conversation_id=self.lane["conversation_id"],
        )
        self.store.publish_file(staged, key)
        with TestSessionLocal() as db:
            artifact = Artifact(
                id=artifact_id,
                project_id=self.lane["project_id"],
                conversation_id=self.lane["conversation_id"],
                originating_run_id=self.lane["run_id"],
                kind="upload",
                media_type="text/plain",
                display_name="observations.csv",
                size_bytes=len(data),
                sha256=expected.sha256,
                relative_storage_key=key,
                status="ready",
                mutability="immutable",
                source="upload",
            )
            db.add(artifact)
            db.commit()
        with TestSessionLocal() as db:
            run = db.get(Run, self.lane["run_id"])
            snapshot = json.loads(run.execution_configuration)
            snapshot["selected_artifacts"] = [expected.model_dump(mode="json")]
            snapshot["allowed_capabilities"] = [
                item.model_dump(mode="json")
                for item in (*self.lane["execution"].allowed_capabilities, self._read_capability())
            ]
            # the loop ceilings this journey's own plan needs, pinned into the
            # snapshot like every other authority: the read step, the failing
            # analyze attempt and its repair attempt are three tool-carrying
            # model requests, and a tool-carrying request is only admitted
            # while one further request can still be reserved - so the leg
            # budget here is three tool calls / four turns / four reservations.
            snapshot["loop_limits"] = {
                **snapshot["loop_limits"],
                "max_tool_calls": 3,
                "max_model_turns": 4,
                "max_generation_attempts": 4,
                "max_total_output_tokens": 24_000,
            }
            pinned = ExecutionConfigV6.model_validate_json(json.dumps(snapshot, sort_keys=True))
            run.execution_configuration = pinned.model_dump_json()
            db.commit()
        self.lane["execution"] = pinned
        return expected

    def _save_plan_with_read_step(self):
        """Approve the plan revision whose first step is the committed read.

        ``save_plan`` owns the write: the door refuses stale or rewritten
        revisions and stamps the task's own digest, so the executed plan is a
        real saved row - the fixture only hands it the plan document it wants
        approved (the lane's seeded row plus the read step the consuming step
        needs as its input origin).
        """
        from src.openship.runs.tasks.contracts import TaskPlan, TaskStep
        from src.openship.runs.tasks.models import TaskPlanRecord
        from src.openship.runs.tasks.task_context import current_task_context

        with TestSessionLocal() as db:
            seeded = db.query(TaskPlanRecord).filter_by(
                task_id=self.lane["task_id"], revision=1
            ).one()
            context = current_task_context(db, run_id=self.lane["run_id"])
        seeded_plan = TaskPlan.model_validate_json(seeded.plan_json)
        analyze = next(step for step in seeded_plan.steps if step.id == "analyze")
        read_ref = self._read_capability()
        plan = TaskPlan(
            revision=2,
            intent=seeded_plan.intent,
            steps=(
                TaskStep(
                    id="read",
                    intent="Read the selected observations file into this conversation.",
                    capability=read_ref,
                    completion_checks=("The observations file was read in full.",),
                ),
                TaskStep(
                    id="analyze",
                    intent=analyze.intent,
                    depends_on=("read",),
                    capability=analyze.capability,
                    completion_checks=analyze.completion_checks,
                ),
            ),
            available_capabilities=(read_ref, analyze.capability),
            status="validated",
        )
        with TestSessionLocal() as db:
            save_plan(db, self.lane["claim"], plan, expected_revision=1, context=context)
            db.commit()
        return plan

    def _read_capability(self):
        from src.openship.capabilities.catalog import list_capability_manifests
        from src.openship.capabilities.contracts import CapabilityRef

        manifest = next(
            item for item in list_capability_manifests() if item.id == "workspace_read_file"
        )
        return CapabilityRef(
            id=manifest.id,
            version=manifest.version,
            manifest_digest=manifest.manifest_digest,
        )

    def _invocation(self):
        invocation = _lane_invocation(self.lane)
        invocation.context = self.context
        return invocation

    def submit(self, text: str) -> uuid.UUID:
        """Admit the discussion through the maintained session doors.

        The lane's admitted execution already owns the session (the accepted
        lane seeding), so the discussion lands behind that owner: the owner
        door transfers the writer to the live claim and the durable rows show
        the admitted frontier and owner - the run really is admitted, not
        just a message added to a table.
        """
        from src.openship.chat.models import Message
        from src.openship.runs.sessions.admission import acquire_session_owner
        from src.openship.runs.sessions.models import ConversationSession, SessionEntry

        message_id = uuid.uuid4()
        with TestSessionLocal() as db:
            message = Message(
                id=message_id,
                conversation_id=self.lane["conversation_id"],
                run_id=self.lane["run_id"],
                role="user",
                content=text,
            )
            db.add(message)
            db.flush()
            db.commit()
        self.intent_text = text
        with TestSessionLocal() as db:
            entry = SessionEntry(
                session_id=self.lane["session_id"],
                stable_id=f"input:{message_id}",
                sequence=0,
                provenance="message",
                reference_type="message",
                reference_id=str(message_id),
            )
            db.add(entry)
            db.flush()
            owner = acquire_session_owner(db, claim=self.lane["claim"])
            session = db.get(ConversationSession, self.lane["session_id"])
            assert owner.session_id == session.id
            assert session.owner_run_id == self.lane["run_id"]
            db.commit()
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

    def walk(self) -> dict:
        """One connected walk of the compiled graph over the durable thread.

        The lane state enters the COMPILED graph (checkpoints land in the
        shared saver under the session thread), so a restarted worker reads
        back exactly this thread.
        """
        return self.graph.invoke(dict(self.state), config=self.graph_config, durability="sync")

    def restart_worker(self):
        """A fresh maintained worker over the durable thread + saver.

        Mirrors the accepted restart lanes (a NEW ``Worker`` object over the
        durable thread with the shared saver, processing the durable claim),
        not a re-invocation of the graph with a copied state dict. The
        refusal the maintained chat turn sees at this boundary is recorded by
        an observation-only spy on the conversation graph's error door, so the
        test pins the refusal the worker really saw instead of papering it
        over: the restart boundary beyond that edge stays OPEN with owner 19E-PG.
        """
        worker = Worker(
            worker_id=self.lane["claim"].worker_id,
            session_factory=TestSessionLocal,
            checkpointer=self.saver,
        )
        try:
            return worker.process_job(self.lane["claim"])
        finally:
            worker.engine.dispose()

    def followup_context(self, run_id, claim) -> ToolInvocationContext:
        return ToolInvocationContext(
            authorization=AuthorizationContext(
                principal_id=self.lane["user_id"],
                project_id=self.lane["project_id"],
                conversation_id=self.lane["conversation_id"],
                action="execute_tool",
                target_id=str(run_id),
            ),
            execution=self.lane["execution"],
            credential_resolver=lambda _name: None,
            artifact_store=self.store,
            session_factory=TestSessionLocal,
            claim=claim,
        )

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
        from src.openship.runs.sessions.models import ConversationSession

        with TestSessionLocal() as db:
            return db.get(ConversationSession, self.session_id).owner_run_id is None

    def seed_followup_lane(self, claim, plan) -> None:
        """The follow-up task through the maintained ``save_plan`` door.

        ``save_plan`` owns the creation: the task row, its validated plan row
        and the initial repair cycle are the door's own writes - the test only
        hands it the claim, the plan document it wants approved and the
        companion run's own pinned snapshot as the current task context.
        """
        from src.openship.runs.models import Run
        from src.openship.runs.tasks.task_context import TaskExecutionContext
        from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6

        with TestSessionLocal() as db:
            run = db.get(Run, claim.run_id)
            execution = ExecutionConfigV6.model_validate_json(run.execution_configuration)
            context = TaskExecutionContext.from_admitted(
                run_id=claim.run_id,
                execution=execution,
                task_id=None,
                plan_revision=0,
            )
            save_plan(db, claim, plan, expected_revision=0, context=context)
            db.commit()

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
