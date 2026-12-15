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

from src.openship.capabilities.contracts import (
    AuthorizationContext,
    ToolInvocationContext,
)
from src.openship.config import settings
from src.openship.execution.gateway import ToolGateway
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
from tests.test_task_allowances_v6 import (
    _lane_invocation,
    _lane_state,
    _v6_ledger,
)
from tests.test_task_verification_v6 import _store

#: The synthetic credential binding this installation declares. Not a real
#: deployment or key: fixture sentinel only.  # rayloc:ignore
_PROFILE_SPEC = _profile_spec("fixture-profile")
_PROFILE_SPEC["capabilities"]["tool_calls"] = True
#: this installation declares a five-reservation run attempt budget: the
#: lane's typed-yes chat leg plus the journey's three tool-carrying model
#: legs each stay admitted while one further request can still be reserved
#: (the runner's retry budget above it stays bounded by the same
#: declaration).
_PROFILE_SPEC["limits"] = {"max_attempts": 5}

#: The bounded refusal the sandbox wire raises when a dispatch exceeds the
#: scenario's leg table: unexpected sandbox work is never absorbed by
#: repeating the last leg.
class _SandboxLegsExhausted(Exception):
    """the scenario's sandbox leg table has no leg for this dispatch"""


#: The bounded refusals the lane raises BEFORE the plan-approval door is reached
#: (the door itself validates the human authority: ``apply_decision`` reads the
#: owner scope for ``principal_id`` and refuses unless the decision row's actor
#: and the task's initiator are that same user). A model-shaped answer is never
#: a human authority, and only an exact typed word maps onto an action.
class _ModelAnswerNotHumanAuthority(Exception):
    """a model-shaped answer was offered as the human authority behind a decision"""


class _HumanAnswerUnavailable(Exception):
    """a user turn whose text is not one of the exact decision words was offered"""


def _human_decision_action(typed: str) -> str:
    """EXACT-match map of a human turn's typed text onto the door's vocabulary.

    Nothing is defaulted: only the exact words ``yes`` and ``no`` carry the
    ``confirm``/``reject`` action the maintained plan-confirmation door accepts
    (``runs/tasks/decisions.py:250`` whitelists exactly those two), every other
    text is refused with its own bounded error.
    """
    text = typed.strip()
    if text == "yes":
        return "confirm"
    if text == "no":
        return "reject"
    raise _HumanAnswerUnavailable(
        f"only an exact typed yes or no carries human authority: {text!r} is "
        "not in the decision vocabulary and is never defaulted to confirm"
    )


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
        if dispatch_index >= len(self.legs):
            raise _SandboxLegsExhausted(
                f"the scenario declares {len(self.legs)} sandbox leg(s); "
                f"sandbox dispatch {dispatch_index + 1} has no leg to answer "
                "from, and the wire never repeats an earlier one"
            )
        return self.legs[dispatch_index]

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
        widen_loop_limits: bool = False,
        episode_limits: dict | None = None,
        cycle_budget: int | None = None,
        intent_text: str = (
            "Chart the supplied observations and report their averages."
        ),
    ):
        self.cycle_budget = cycle_budget
        if cycle_budget is not None:
            #: an explicitly labeled scenario allowance, never the default proof:
            #: the deployment's own attempt allowance is raised BEFORE the
            #: maintained cycle door creates the repair cycle, so the row that
            #: door writes carries this scenario's allowance, and the loop
            #: ceilings the machinery reads back admit it. Every default-ceiling
            #: proof runs with this setting untouched at its deployment default
            #: (3, ``config.py:34``) and never cites a labeled scenario.
            monkeypatch.setattr(
                settings, "planning_v2_total_attempts_per_cycle", cycle_budget
            )
        self.intent_text = intent_text
        configure_profiles(monkeypatch, [_PROFILE_SPEC], "fixture-profile")
        #: synthetic credential binding; a sentinel value, never a real key
        monkeypatch.setenv("FIXTURE_KEY", "sentinel-credential-value")  # rayloc:ignore
        self.store = _store(monkeypatch, tmp_path)
        from src.openship.workspace.store import ConversationWorkspaceStore

        self.workspace_root = tmp_path / "workspaces"
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(settings, "workspace_root", self.workspace_root)
        self.workspace_store = ConversationWorkspaceStore(self.workspace_root)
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
        # the discussion itself enters through the maintained admission door
        # (``admit_session_input``), which owns the run, the session, the
        # frontier entry and the queued command; the claim comes back from the
        # maintained v6 command door (``claim_run``), so the lease the walk
        # runs under is the queue's own write, not a hand-made one. Only the
        # durable TASK authority (task row, initial plan row) only is seeded here
        # - even the initial repair cycle comes from the MAINTAINED cycle door;
        # the v6 planner/verify edge that would produce those rows credential-free
        # stays OPEN (owner 19E-PG), and this fixture never claims otherwise.
        # the deployment ceiling this installation runs under: the read
        # capability the plan's first step names is enabled alongside python
        # here, before the run pinned its policy revision, so the read step
        # carries the same pinned-policy authority the python step does.
        monkeypatch.setattr(settings, "tool_enabled_ids", "python_execute,workspace_read")
        # deployment sizing stays the deployment's OWN default here: the
        # attempt ceiling every ceiling test below pins is the settings row
        # unread (planning_v2_total_attempts_per_cycle = 3, ``config.py:34``),
        # and the cycle row's value is whatever the MAINTAINED cycle door
        # writes from that setting - the fixture never inserts it. Only an
        # explicitly labeled scenario passes ``cycle_budget``: a scenario that
        # needs more reservations admitted raises the allowance itself, and no
        # default-ceiling proof ever cites one.
        # this installation's sandbox mount is the catalog the lane seed
        # installed; a fresh Worker re-reads the mount through the loader, so
        # pin that same mount to stay mounted instead of a second load of a
        # default file this fixture installation never wrote.
        # the sandbox catalog this installation mounts: the reviewed lane
        # catalog, installed before the run pins its own profile catalog.
        from tests.test_task_profile_selection import _all_profiles, _catalog

        # The mount belongs to this journey's turn: monkeypatch restores the
        # installation's previous mount at teardown, so a later module in the
        # same lane process sees what it started with, not this catalog.
        monkeypatch.setattr(
            "src.openship.sandboxes.profiles._runtime_catalog",
            _catalog(_all_profiles()),
        )
        monkeypatch.setattr(settings, "planning_v2_enabled", True)
        mounted_catalog = runtime_catalog()
        monkeypatch.setattr(
            "src.openship.sandboxes.profiles.load_runtime_catalog",
            lambda _path=None: mounted_catalog,
        )
        # the discussion itself enters through the maintained admission door
        # (``admit_session_input``), which owns the run, the session, the
        # frontier entry and the queued command; the claim comes back from the
        # maintained v6 command door (``claim_run``), so the lease the walk
        # runs under is the queue's own write, not a hand-made one. Only the
        # durable TASK authority (task row, initial plan row) only is seeded here
        # - even the initial repair cycle comes from the MAINTAINED cycle door;
        # the v6 planner/verify edge that would produce those rows credential-free
        # stays OPEN (owner 19E-PG), and this fixture never claims otherwise.
        self.lane = self._admitted_lane(episode_limits=episode_limits)
        # a v6 Python dispatch only runs on bytes the durable task binding
        # pins: the observations input lands through the store door, the run
        # re-pins its own snapshot with that selection and with the read
        # capability the plan's first step names, and the durable binding is
        # written at the step's dispatch by the maintained step-level selector
        # over the committed workspace-read origin - input bytes only, never
        # an operation outcome.
        self.input_ref = self._task_input_authority()
        self.seed_workspace_file(
            "observations.csv",
            fixture_stages.OBSERVATION_CSV_BYTES.decode("utf-8"),
        )
        self._save_plan_with_read_step()
        if widen_loop_limits:
            from tests.test_python_repair_loop_v6 import _widen_v6_loop_limits

            _widen_v6_loop_limits(self.lane)
        self.script = load_script(scenario)
        # the pre-generated script's tool legs name the lane's pinned input
        # artifact or workspace file: the fixture composes the scripted call
        # with the lane identity; the maintained doors still resolve and
        # authorize it.
        for entry in self.script:
            call = entry.get("answer", {}).get("tool_call")
            if call is None:
                continue
            if call.get("name") == "python_execute":
                call["arguments"]["input_ids"] = {"observations.csv": str(self.input_ref.id)}
            elif call.get("name") == "workspace_read":
                max_bytes = call.get("arguments", {}).get("max_bytes", 4096)
                call["arguments"] = {
                    "operation": "read_file",
                    "path": "observations.csv",
                    "max_bytes": max_bytes,
                }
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

    def seed_workspace_file(self, path: str, content: str) -> dict:
        """Seed one UTF-8 file in this lane's real conversation workspace."""
        return self.workspace_store.write_file(
            self.lane["conversation_id"], path, content
        )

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
            workspace_store=self.workspace_store,
        )

    def _admitted_lane(self, *, episode_limits: dict | None):
        """The lane's discussion admitted through the MAINTAINED session door.

        ``admit_session_input`` owns the run, the session, the frontier
        ``SessionEntry`` and the queued command; ``claim_run`` hands back the
        lease the walk runs under, so the claim is the queue's own write. What
        this fixture still seeds is the durable TASK authority only (task row,
        the initial plan row) - and even the initial repair cycle comes from
        the MAINTAINED cycle door (``create_initial_repair_cycle``, which reads
        the deployment's ``planning_v2_total_attempts_per_cycle``), never from a
        fixture-inserted count. The v6 planner edge that would write the task
        rows from a real assessment is an OPEN gate (owner 19E-PG), and the
        approval leg below proves that the seeded row is the row a human
        decision actually approved.
        """
        import json
        import uuid

        from src.openship.auth.models import User
        from src.openship.capabilities.catalog import list_capability_manifests
        from src.openship.capabilities.contracts import CapabilityRef
        from src.openship.chat.models import Conversation, Message
        from src.openship.messaging.models import MessageTransportState
        from src.openship.runs.inbox.models import ConversationInboxEntry
        from src.openship.runs.models import Outbox, Run, RunJob
        from src.openship.runs.queue import claim_run
        from src.openship.runs.sessions.admission import admit_session_input
        from src.openship.runs.sessions.models import (
            ConversationSession,
            SessionEntry,
        )
        from src.openship.runs.tasks.contracts import TaskContext, TaskPlan, TaskStep
        from src.openship.runs.tasks.models import (
            TaskPlanRecord,
            TaskRecord,
        )
        from src.openship.runs.tasks.v6_contracts import ExecutionConfigV6
        from src.openship.runs.tasks.v6_state import create_initial_repair_cycle
        from src.openship.workspace.models import Project

        manifest = next(item for item in list_capability_manifests() if item.id == "python_execute")
        python_ref = CapabilityRef(
            id=manifest.id,
            version=manifest.version,
            manifest_digest=manifest.manifest_digest,
        )
        plan = TaskPlan(
            revision=1,
            intent=self.intent_text,
            steps=(
                TaskStep(
                    id="analyze",
                    intent=self.intent_text,
                    capability=python_ref,
                    completion_checks=("The chart and averages both exist.",),
                ),
            ),
            available_capabilities=(python_ref,),
            status="validated",
        )
        with TestSessionLocal() as db:
            suffix = uuid.uuid4().hex
            user = User(
                username=f"lane_{suffix}", email=f"lane_{suffix}@test", password_hash="x"
            )
            db.add(user)
            db.flush()
            project = Project(owner_user_id=user.id, name=suffix)
            db.add(project)
            db.flush()
            conversation = Conversation(user_id=user.id, project_id=project.id, title="lane")
            db.add(conversation)
            db.flush()
            user_id, project_id, conversation_id = user.id, project.id, conversation.id
            transport = db.get(MessageTransportState, 1)
            assert transport is not None, "the migration seeds the transport gate"
            transport.active = transport.execution_open = True
            lane_transport_epoch = transport.transport_epoch
            db.flush()
            message = Message(
                conversation_id=conversation_id,
                role="user",
                content=self.intent_text,
            )
            db.add(message)
            db.flush()
            message_id = message.id
            db.add(
                ConversationInboxEntry(
                    conversation_id=conversation_id,
                    message_id=message_id,
                    client_request_id=str(uuid.uuid4()),
                    request_digest="a" * 64,
                    sequence=1,
                    disposition="queued",
                    status="queued",
                    request_json=json.dumps(
                        {
                            "enable_tools": True,
                            "provider_profile_id": "fixture-profile",
                            "agent_mode": "auto",
                        }
                    ),
                )
            )
            db.flush()
            admitted = admit_session_input(
                db,
                user_id=user_id,
                conversation_id=conversation_id,
                message_id=message_id,
                through_sequence=1,
            )
            admitted_id = admitted.id
            session_id = admitted.session_id
            assert admitted.status == "queued", "the door admits behind the frontier"
            session = db.get(ConversationSession, session_id)
            assert session.input_frontier == 1
            assert (
                db.query(SessionEntry).filter_by(session_id=session_id).count() == 1
            ), "the door wrote the frontier entry itself"
            outbox_row = db.query(Outbox).filter_by(run_id=admitted_id).one()
            assert outbox_row.destination == "command", "the door queued the command"
            outbox_generation = outbox_row.dispatch_generation
            decision = claim_run(
                db,
                run_id=admitted_id,
                generation=outbox_generation,
                epoch=transport.transport_epoch,
                worker_id="lane-worker",
                lease_seconds=600,
            )
            assert decision.kind == "claimed", f"the queue refused: {decision.kind}"
            claim = decision.claim
            run_row = db.get(Run, admitted_id)
            assert run_row.status == "running" and run_row.fence == claim.fence
            job_row = db.query(RunJob).filter_by(run_id=admitted_id).one()
            assert job_row.lease_until is not None and job_row.owner_id == "lane-worker"
            db.commit()
        with TestSessionLocal() as db:
            run_row = db.get(Run, admitted_id)
            task_row = TaskRecord(
                run_id=admitted_id,
                project_id=project_id,
                conversation_id=conversation_id,
                initiator_id=user_id,
                scope="conversation",
                mode="auto",
                graph_version=6,
                current_revision=1,
                status="planned",
                digest=plan.digest,
                fence=claim.fence,
                context_json=TaskContext(
                    root_run_id=admitted_id,
                    project_id=project_id,
                    conversation_id=conversation_id,
                    initiator_id=user_id,
                    scope="conversation",
                    mode="auto",
                    graph_version=6,
                    original_intent=self.intent_text,
                ).model_dump_json(),
                counters_json="{}",
            )
            db.add(task_row)
            db.flush()
            db.add(
                TaskPlanRecord(
                    task_id=task_row.id,
                    run_id=admitted_id,
                    revision=1,
                    digest=plan.digest,
                    status="validated",
                    plan_json=plan.model_dump_json(),
                )
            )
            db.flush()
            # the initial repair cycle is the MAINTAINED cycle door's own write:
            # it reads the deployment's planning_v2_total_attempts_per_cycle, so
            # the ceiling the ceiling tests pin is that row, never a count this
            # fixture inserted.
            create_initial_repair_cycle(db, task=task_row)
            db.commit()
            return {
                "run_id": run_row.id,
                "message_id": message_id,
                "project_id": project_id,
                "conversation_id": conversation_id,
                "user_id": user_id,
                "session_id": session_id,
                "task_id": task_row.id,
                "claim": claim,
                "transport_epoch": lane_transport_epoch,
                "execution": ExecutionConfigV6.model_validate_json(
                    run_row.execution_configuration
                ),
                "python_ref": python_ref,
                "policy_revision": run_row.tool_policy_revision,
            }

    def _task_input_authority(self):
        """Set up the task input authority through the maintained doors.

        The observations bytes land as a real durable artifact via the store
        door (stage + publish) and the run re-pins its own snapshot with that
        selection plus the read capability the plan's first step names. The
        durable task binding is NOT written here: at the consuming step the
        maintained step-level selector writes it from the committed
        workspace-read origin (``bind_task_inputs_for_step``), so this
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
                for item in dict.fromkeys(
                    (*self.lane["execution"].allowed_capabilities, self._read_capability())
                )
            ]
            # the loop ceilings stay exactly as the admission door declared
            # them: this lane never widens a loop limit, so every ceiling the
            # ceiling tests below pin is the deployment's own row (the fixture
            # only adds the read capability the plan's first step names and
            # the input selection - authorities, not budgets).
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
            item for item in list_capability_manifests() if item.id == "workspace_read"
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
        """The discussion's admission is the MAINTAINED door's own write.

        The lane admitted this very message through ``admit_session_input``
        (the run, the session, the frontier ``SessionEntry`` and the queued
        command are the door's rows); handing the same message back asks the
        door to re-admit it, which stays idempotent and returns the same run -
        so the pinned frontier and owner transfer are the door's writes, never
        a fixture's.
        """
        from src.openship.runs.sessions.admission import (
            acquire_session_owner,
            admit_session_input,
        )
        from src.openship.runs.sessions.models import ConversationSession

        assert text == self.intent_text, (
            "submit admits the discussion the lane pinned; a different text "
            "would be a different message and must go through the door itself"
        )
        with TestSessionLocal() as db:
            session_before = db.get(ConversationSession, self.lane["session_id"])
            assert session_before.owner_run_id == self.lane["run_id"]
            admitted = admit_session_input(
                db,
                user_id=self.lane["user_id"],
                conversation_id=self.lane["conversation_id"],
                message_id=self.lane["message_id"],
                through_sequence=session_before.input_frontier,
            )
            assert admitted.id == self.lane["run_id"], (
                "the door's replay returns the run it admitted: no second "
                "run, no hand-written session entry"
            )
            owner = acquire_session_owner(db, claim=self.lane["claim"])
            assert owner.session_id == self.lane["session_id"]
            assert session_before.input_frontier == 1
            db.commit()
        return self.lane["run_id"]

    def chat_turn(self, content: str) -> str:
        """One chat model turn through the MAINTAINED runner and adapter doors.

        ``run_model_turn`` builds the adapter through the registry factory
        this lane installed (the scripted transport stands in for the SDK at
        its outermost edge only), so the reply below really is the typed text
        the lane's own model leg produced - no canned client answer.
        """
        import time
        from asyncio import run as _run

        from src.openship.providers.attempts import DatabaseAttemptRecorder
        from src.openship.providers.contracts import (
            ChatMessage,
            ModelRequest,
            RunModelConfig,
        )
        from src.openship.providers.control import InvocationControl
        from src.openship.providers.runner import (
            authorize_current_profile,
            run_model_turn,
        )

        config = RunModelConfig.model_validate_json(self.state["model_configuration"])
        request = ModelRequest(
            messages=(ChatMessage(role="user", content=content),),
            max_output_tokens=128,
        )
        recorder = DatabaseAttemptRecorder(
            lambda: TestSessionLocal(),
            self.lane["run_id"],
            self.lane["claim"].fence,
            commit_each=True,
        )
        control = InvocationControl(
            deadline=time.monotonic() + 60,
            clock=time.monotonic,
            stop=lambda: False,
        )
        turn = _run(
            run_model_turn(
                request,
                config,
                control,
                recorder,
                authorize_profile=authorize_current_profile,
            )
        )
        return str(turn.text)

    def confirm_plan_through_decision(self, message_id) -> None:
        """Apply a decision from FIXTURE-CONSTRUCTED COMMAND INPUT for a user turn.

        FIXTURE-CONSTRUCTED, not a live-client transport: this fixture AUTHORS
        the user-role ``Message`` and its inbox request itself and hands
        ``apply_decision`` a bound command for the authenticated principal. What
        the tests prove is the PRODUCT DOOR's checks on that supplied input:
        ``get_owned_conversation_scope(owner_id=principal_id, ..., for_update=True)``
        validates the principal, the decision row's ``actor_id`` and the task's
        ``initiator_id`` must both be that user, and the command must bind the
        durable request row (``client_request_id``, ``plan_revision``,
        ``expected_digest``, whitelisted action). What is NOT proven and stays
        OPEN with an owner: a real client transporting a bound approval and any
        PRODUCT conversion of plain chat text into a decision command (owners
        19G authenticated transport / 19H; the 19E live-client approval leg stays
        OPEN). The exact-match map (``yes``→``confirm``, ``no``→``reject``,
        anything else refused - never defaulted) and the model-answer refusal are
        TEST-SIDE rules of this fixture - the door itself does not judge who
        authored a ``Message`` - and the tests' spy pins show the door is never
        even invoked on those refusal paths.
        """
        from datetime import UTC, datetime

        from src.openship.chat.models import Message
        from src.openship.runs.inbox.models import ConversationInboxEntry
        from src.openship.runs.models import RunJob
        from src.openship.runs.queue import claim_run
        from src.openship.runs.tasks.contracts import TaskDecisionCommand
        from src.openship.runs.tasks.decisions import apply_decision
        from src.openship.runs.tasks.models import TaskDecisionRecord

        with TestSessionLocal() as db:
            open_rows = db.query(TaskDecisionRecord).filter_by(
                run_id=self.lane["run_id"], state="open"
            ).all()
            assert len(open_rows) == 1, "the park wrote exactly one open request"
            parked_request = open_rows[0]
            turn = db.get(Message, message_id)
            if turn is None:
                raise _ModelAnswerNotHumanAuthority(
                    f"no conversation turn {message_id} exists: a model answer "
                    "is not a turn a human authored"
                )
            if turn.role != "user":
                raise _ModelAnswerNotHumanAuthority(
                    f"the turn behind this decision is {turn.role!r}, not a user "
                    "turn: a model-shaped answer carries no human authority and "
                    "has no client request of its own to cite"
                )
            requests = db.query(ConversationInboxEntry).filter_by(
                conversation_id=self.lane["conversation_id"],
                message_id=message_id,
            ).all()
            if len(requests) != 1:
                raise _ModelAnswerNotHumanAuthority(
                    "that user turn has no inbox request of its own: the "
                    "decision command must cite the request the turn was made "
                    "under"
                )
            action = _human_decision_action(turn.content)
            apply_decision(
                db,
                principal_id=self.lane["user_id"],
                run_id=self.lane["run_id"],
                command=TaskDecisionCommand(
                    client_request_id=uuid.UUID(str(requests[0].client_request_id)),
                    request_id=parked_request.request_id,
                    plan_revision=parked_request.plan_revision,
                    expected_digest=parked_request.expected_digest,
                    action=action,
                ),
                now=datetime.now(UTC),
            )
            db.commit()
        with TestSessionLocal() as db:
            job = db.query(RunJob).filter_by(run_id=self.lane["run_id"]).one()
            decision = claim_run(
                db,
                run_id=self.lane["run_id"],
                generation=job.dispatch_generation,
                epoch=self.lane["transport_epoch"],
                worker_id=self.lane["claim"].worker_id,
                lease_seconds=600,
            )
            assert decision.kind == "claimed", f"the queue refused: {decision.kind}"
            self.lane["claim"] = decision.claim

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
        not a re-invocation of the graph with a copied state dict. What this
        boundary demonstrates is the maintained refusal recorded on the
        PRODUCT rows - the run reads back ``failed``/``execution_interrupted``
        with nothing new minted across the boundary. The committed-effects
        REPLAY this lane must eventually show through a restarted worker stays
        OPEN with owner 19E-PG (the recorded ``entry_reconcile`` gate), and a
        refusing worker is never called a replay.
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
            workspace_store=self.workspace_store,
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
