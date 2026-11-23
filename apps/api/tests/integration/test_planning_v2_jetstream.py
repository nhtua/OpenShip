"""Planning-v2 recovery qualified over the authenticated lane broker.

The lane's own authenticated JetStream broker (its topology comes from the
maintained contract, opened by the 19G fixture), 19A's owned PostgreSQL schema
at the Alembic head, and the maintained transport doors -
``relay._record_envelope``, ``publish_record``, ``_settle_publication``,
``claim_outbox_batch``, ``prepare_run_delivery``/``settle_run_delivery``,
``claim_run``/``park_task_wait``, ``expire_task_decisions`` and
``apply_task_decision_v2``. Broker deliveries are counted at the broker (pull
observations and ``num_delivered``), and the committed effect this lane counts
is the durable ``ProviderAttempt`` row the maintained ``DatabaseAttemptRecorder``
writes under the worker's fence through the maintained runner over 19E's strict
scripted transport - never a fake success.

What the five cases pin, at the maintained doors under a fixture-driven worker
(NOT under the maintained ``Worker.process_job`` scheduling): broker deliveries
exceed committed effects, so redelivery is OBSERVED at the broker and never
re-funded; an obsolete dispatch generation is acked without acquiring the
current run; a publish/commit/ack crash leaves exactly ONE committed effect and
ONE admission proof, and the restarted delivery's decision is DEFERRED by the
still-live lease and its ack is accepted once - the test acks the fetched broker
copy MANUALLY, so lease-expiry recovery and the maintained ack path are NOT
demonstrated here; a lost final-answer notice is republished once under the same
identity; and a durable wait parks and releases its lease while its grant-bearing
successor command is observed claimable once through the DIRECT ``claim_run``
door, the broker copy fetched once and left UNACKED, with the grant/allowance/
charge dimensions of the task ledger unchanged.

The v6 planner's own graph execution is NOT claimed here: the recorded 19E gate
(``verify_step_v6`` refusing ``plan_invalid`` on the maintained save door's plan
row) stays open and unreached by this module, so nothing here substitutes a
planner success for it.

What this module deliberately does NOT cover, recorded OPEN with owner 19G:
the fixture's ``LaneWorker`` stands in for the maintained ``Worker.process_job``
scheduling and the failure-handoff relay (``failure_handoff_state`` and
``publish_failure_handoff``), so maintained worker scheduling and failure
handoff are UNCOVERED here; the wait/successor case routes the successor claim
through the durable command's ``claim_run`` door while the broker copy is only
observed fetched and unacked - routing the successor's OWN delivery through the
fetched-message ``prepare_run_delivery``/ack path is OPEN; and in the crash
case the restarted delivery's deferred decision is honoured and acked without
duplication, but lease-EXPIRY recovery (an expired lease re-taken) is OPEN.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import uuid as uuid_module
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import nats
import pytest
import pytest_asyncio
from nats.aio.msg import Msg
from nats.errors import TimeoutError as NatsTimeoutError

from src.openship.auth.models import User
from src.openship.chat.models import Conversation, Message
from src.openship.config import settings
from src.openship.events.service import append_event
from src.openship.messaging import relay
from src.openship.messaging.consumer import RunConsumer
from src.openship.messaging.delivery import prepare_run_delivery, settle_run_delivery
from src.openship.messaging.models import MessageDisposition, MessageTransportState
from src.openship.messaging.outbox import enqueue_event, enqueue_run
from src.openship.messaging.relay import (
    _settle_publication,
    claim_outbox_batch,
    publish_record,
)
from src.openship.providers.contracts import (
    ChatMessage,
    ModelRequest,
    RunLimits,
    RunModelConfig,
)
from src.openship.providers.control import InvocationControl
from src.openship.providers.runner import run_model_turn
from src.openship.runs.models import Event, Outbox, ProviderAttempt, Run, RunJob
from src.openship.runs.queue import claim_run, finalize
from src.openship.runs.sessions.models import ConversationSession
from src.openship.runs.tasks.allowances import allowance_row
from src.openship.runs.tasks.contracts import TaskContext
from src.openship.runs.tasks.decisions import expire_task_decisions, park_task_wait
from src.openship.runs.tasks.models import (
    TaskDecisionRecord,
    TaskGrantRecord,
    TaskPlanRecord,
    TaskRecord,
)
from src.openship.runs.tasks.task_context import TaskExecutionContext
from src.openship.runs.tasks.v6_contracts import (
    ConversationEpisodeLimits,
    ExecutionConfigV6,
    TaskDecisionCommandV2,
    TaskPlanV2,
)
from src.openship.runs.tasks.v6_decisions import (
    apply_task_decision_v2,
    prepare_continuation_request,
)
from src.openship.runs.worker import DatabaseAttemptRecorder
from src.openship.sandboxes.profile_schema import ProfileCatalog, catalog_digest
from src.openship.workspace.models import Project
from tests.fixtures.planning_v2 import broker as broker_module
from tests.fixtures.planning_v2.broker import open_broker_scope
from tests.fixtures.planning_v2.model_transport import (
    StrictScriptTransport,
    install_static_model,
    load_script,
)
from tests.fixtures.planning_v2.pg_scope import (
    PG_LANE_SELECTOR,
    open_pg_scope,
    require_lane,
)
from tests.providers.conftest import qualified_profile

JETSTREAM_SELECTOR = "OPENSHIP_TEST_PLANNING_V2_JETSTREAM"

#: The maintained contract's names for one installation: the stream commands
#: take and the inbox every pull in this module binds.
COMMAND_STREAM = "OS_RUNS"
COMMAND_CONSUMER = "run-v1"
EVENT_STREAM = "OS_EVENTS"
#: Credential-free sentinel installation: the fixture-generated lane conf and the
#: contract stream names derive from this UUID, and the schema gate carries the
#: SAME identity, so the broker and the durable lane agree on one installation.
#: A supplied ``TEST_NATS_INSTALLATION_ID`` overrides it.
LANE_INSTALLATION_ID = "00000000-0000-0000-0000-000000006a00"

pytestmark = [pytest.mark.jetstream, pytest.mark.asyncio]


def _installation_id() -> uuid_module.UUID:
    """The installation identity the schema gate and the broker agree on."""
    if not require_lane(os.environ, JETSTREAM_SELECTOR):
        pytest.skip("the planning-v2 JetStream lane is not selected")
    configured = os.environ.get("TEST_NATS_INSTALLATION_ID") or LANE_INSTALLATION_ID
    return uuid_module.UUID(configured)


def _command_subject(installation_id: uuid_module.UUID) -> str:
    return f"openship.{installation_id.hex}.v1.command.run.execute"


@pytest.fixture
def planning_pg(tmp_path, monkeypatch):
    """19A's owned schema at the head, carrying this lane's installation."""
    if not require_lane(os.environ, PG_LANE_SELECTOR):
        pytest.skip("the planning-v2 PostgreSQL lane is not selected")
    if not require_lane(os.environ, JETSTREAM_SELECTOR):
        pytest.skip("the planning-v2 JetStream lane is not selected")
    with open_pg_scope(os.environ.get("TEST_POSTGRES_URL", ""), workdir=tmp_path) as scope:
        monkeypatch.setattr(settings, "database_url", scope.sql_url)
        with scope.sessions() as db:
            state = db.get(MessageTransportState, 1)
            assert state is not None
            state.installation_id = _installation_id()
            db.commit()
        yield scope


@pytest_asyncio.fixture
async def lane_broker(planning_pg):
    """The lane's own authenticated broker: THIS context generates the conf.

    Per test on purpose: a fresh store, a fresh per-run nonce and a fresh single
    publish principal whose credentials only this context holds, so the lane-
    exclusive boundary is BOUND to the server this context started from exactly
    that file - nothing is shared across contexts, and the teardown removes only
    this container and its store. Request subscriptions live on the test's own
    loop, so the broker is opened per test.
    """
    handle = broker_module._generate_lane_broker(installation_id=_installation_id())
    broker_module._launch_lane_broker(handle)
    try:
        async with open_broker_scope(
            installation_id=_installation_id(),
            expected_nonce=handle["nonce"],
            server_url=handle["url"],
            auth_file=handle["auth_file"],
            conf_file=handle["conf_file"],
        ) as scope:
            scope.lane_handle = handle
            yield scope
    finally:
        broker_module._teardown_lane_broker(handle)


def _planning_lane(sessions, *, dispatch_generation: int = 1, task_fence: int = 0) -> dict:
    """One v6 planning lane: run, session lineage, command intent, task ledger.

    The durable rows are the maintained model classes; the doors this module
    exercises are the product's own. The planner graph is not driven here.
    """
    installation_id = _installation_id()
    with sessions() as db:
        state = db.get(MessageTransportState, 1)
        state.active = True
        state.execution_open = True
        suffix = uuid_module.uuid4().hex[:12]
        user = User(
            username=f"jetstream_{suffix}",
            email=f"jetstream_{suffix}@example.test",
            password_hash="test-only",
        )
        db.add(user)
        db.flush()
        project = Project(owner_user_id=user.id, name="planning v2 broker lane")
        db.add(project)
        db.flush()
        conversation = Conversation(user_id=user.id, project_id=project.id)
        db.add(conversation)
        db.flush()
        session_row = ConversationSession(
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=1,
            graph_version=6,
            state_version=1,
            input_frontier=1,
            status="active",
        )
        db.add(session_row)
        db.flush()
        run = Run(
            conversation_id=conversation.id,
            project_id=project.id,
            session_id=session_row.id,
            graph_version=6,
            status="queued",
            fence=0,
        )
        db.add(run)
        db.flush()
        session_row.owner_run_id = run.id
        session_row.owner_fence = run.fence
        db.flush()
        catalog = ProfileCatalog.model_validate({"schema_version": 1, "profiles": {}})
        execution = ExecutionConfigV6(
            session_id=session_row.id,
            session_epoch=session_row.epoch,
            input_frontier=0,
            aws_read_catalog_digest="a" * 64,
            task_context=TaskContext(
                root_run_id=run.id,
                project_id=project.id,
                conversation_id=conversation.id,
                initiator_id=user.id,
                scope="conversation",
                mode="auto",
                graph_version=6,
                original_intent="Chart the observations and report the average.",
            ),
            profile_catalog=catalog,
            profile_catalog_digest=catalog_digest(catalog),
            episode_limits=ConversationEpisodeLimits(
                max_plan_steps=4,
                max_tool_calls=6,
                max_model_turns=8,
                max_generation_attempts=8,
                max_output_tokens=32_000,
            ),
        )
        run.execution_configuration = execution.model_dump_json()
        db.flush()
        job = RunJob(
            run_id=run.id,
            fence=0,
            dispatch_generation=dispatch_generation,
            available_at=datetime.now(UTC) - timedelta(seconds=5),
        )
        db.add(job)
        db.flush()
        plan = TaskPlanV2(
            schema_version=2,
            revision=1,
            goal="Chart the observations and report the average.",
            summary="Chart the committed observations, then report the average.",
            steps=(
                {
                    "id": "chart",
                    "title": "Chart the committed observations.",
                    "dependencies": (),
                },
            ),
        )
        plan_json = plan.model_dump_json()
        plan_digest = hashlib.sha256(plan_json.encode("utf-8")).hexdigest()
        task = TaskRecord(
            run_id=run.id,
            project_id=project.id,
            conversation_id=conversation.id,
            initiator_id=user.id,
            mode="auto",
            graph_version=6,
            current_revision=1,
            status="planned",
            digest=plan_digest,
            fence=task_fence,
            context_json=execution.task_context.model_dump_json(),
            verified_outputs_json="[]",
        )
        db.add(task)
        db.flush()
        db.add(
            TaskPlanRecord(
                task_id=task.id,
                run_id=run.id,
                revision=1,
                digest=plan_digest,
                status="validated",
                plan_json=plan_json,
            )
        )
        db.flush()
        row_id = enqueue_run(db, run.id, dispatch_generation, epoch=state.transport_epoch)
        db.flush()
        command_row = db.get(Outbox, row_id)
        assert command_row.subject == _command_subject(installation_id)
        db.commit()
        return {
            "user_id": user.id,
            "project_id": project.id,
            "conversation_id": conversation.id,
            "session_id": session_row.id,
            "session_epoch": session_row.epoch,
            "run_id": run.id,
            "task_id": task.id,
            "execution_json": run.execution_configuration,
            "plan_revision": 1,
            "plan_digest": plan_digest,
            "command_row_id": command_row.id,
            "command_message_id": command_row.message_id,
            "dispatch_generation": dispatch_generation,
            "transport_epoch": command_row.transport_epoch,
        }


def _command_envelope(sessions, lane) -> relay.OutboxEnvelope:
    """The one command this database says carries the lane's admission."""
    with sessions() as db:
        return relay._record_envelope(
            db.get(Outbox, lane["command_row_id"]),
            db.get(MessageTransportState, 1),
            uuid_module.uuid4(),
            event=None,
            run=db.get(Run, lane["run_id"]),
            job=db.query(RunJob).filter_by(run_id=lane["run_id"]).one(),
        )


def _effect_count(sessions, run_id) -> int:
    with sessions() as db:
        return len(db.query(ProviderAttempt).filter_by(run_id=run_id).all())


async def _committed_model_effect(sessions, monkeypatch, *, run_id, fence) -> int:
    """One committed model leg: the maintained runner over 19E's transport.

    Returns the durable ``ProviderAttempt`` rows this leg wrote under the
    worker's fence - the count this lane compares against broker deliveries.
    """
    before = _effect_count(sessions, run_id)
    config = RunModelConfig(
        schema_version=1,
        primary=qualified_profile(adapter="openai", endpoint="127.0.0.1:1"),
        limits=RunLimits(max_attempts=1, max_output_tokens=16),
        binding_origin="submission",
    )
    transport = StrictScriptTransport(load_script("fallback-refusal"))
    build_client_calls: list = []
    install_static_model(monkeypatch, transport, poison_factory_calls=build_client_calls)
    recorder = DatabaseAttemptRecorder(sessions, run_id, fence, commit_each=True)
    await run_model_turn(
        ModelRequest(
            messages=(ChatMessage(role="user", content="review the plan"),),
            max_output_tokens=16,
        ),
        config,
        InvocationControl(deadline=5.0, clock=lambda: 0.0, stop=lambda: False),
        recorder,
    )
    assert transport.requests == 1
    assert build_client_calls == [], "the real SDK client factory never built"
    return _effect_count(sessions, run_id) - before


def _delivery_proofs(sessions, message_id) -> list[str]:
    with sessions() as db:
        return [
            row.disposition
            for row in db.query(MessageDisposition).filter_by(message_id=message_id).all()
        ]


async def _lane_client(scope):
    """One runtime-role connection: the lane's own role credentials, by handle.

    Reads the runtime user of THIS context's generated lane auth (role NAME only;
    values never rendered) and connects the runtime inbox - the same role split
    the maintained qualification script pins - so the maintained consumer pulls
    through the runtime inbox only.
    """
    handle = scope.lane_handle
    auth = broker_module.lane_role_credentials(handle, "runtime")
    return await nats.connect(
        handle["url"],
        user=auth["user"],
        password=auth["password"],  # rayloc:ignore
        name="openship-planning-v2-runtime",
        inbox_prefix=b"_INBOX.runtime",
        connect_timeout=2,
        reconnect_time_wait=0.05,
        allow_reconnect=True,
    )


def _run_coroutine_alongside_loop(coro):
    """Run one coroutine to completion on its own loop, in its own thread.

    The maintained worker's ``process_job`` is synchronous while the model leg
    is a coroutine: the thread loop keeps the two loops apart so the enclosing
    consumer loop never re-enters it.
    """
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _lane_worker_factory(sessions, effects, monkeypatch):
    """The lane's delivery worker over the maintained ``RunConsumer`` pool.

    Same shape the accepted relay lane pins: thread identity check, a
    supervision lease, the committed model leg under the worker's fence, and
    ``False`` so only committed durable state authorizes the broker ACK.
    """

    class LaneWorker:
        Session = sessions
        worker_id = "planning-v2-lane"

        def __init__(self):
            self.thread = threading.get_ident()
            self.closed = False

        def _ownership_lost(self, db, run_id, fence):
            run = db.query(Run).filter_by(id=run_id).populate_existing().one_or_none()
            job = (
                db.query(RunJob)
                .filter_by(run_id=run_id)
                .populate_existing()
                .one_or_none()
            )
            return (
                run is None
                or run.status != "running"
                or run.fence != fence
                or job is None
                or job.fence != fence
                or job.owner_id != self.worker_id
            )

        def process_job(self, claim, *, supervision=None):
            assert threading.get_ident() == self.thread
            assert supervision is not None
            with self.Session() as db:
                run = db.get(Run, claim.run_id)
                assert run.status == "running", run.status
                assert run.fence == claim.fence
            _run_coroutine_alongside_loop(
                _committed_model_effect(
                    sessions, monkeypatch, run_id=claim.run_id, fence=claim.fence
                )
            )
            with self.Session() as db:
                assert finalize(
                    db, claim.run_id, claim.fence, {"status": "success"}
                ), "only committed state authorizes the ack"
            effects.append(claim.run_id)
            return False

        def close(self):
            assert threading.get_ident() == self.thread
            self.closed = True

    return LaneWorker


async def test_duplicate_and_out_of_order_delivery_do_not_duplicate_effects(
    planning_pg, lane_broker, monkeypatch
):
    """TWO broker deliveries of one command still commit one effect.

    The transport publishes a duplicate of the same command (same message
    identity, one copy in the stream); the consumer pulls it, the first ack is
    lost through a forced reconnect and the broker redelivers the SAME copy -
    so the two deliveries are of ONE command. The maintained doors own every
    decision; the broker's own delivery counter is what this lane compares
    against committed effects.
    """
    sessions = planning_pg.sessions
    lane = _planning_lane(sessions, dispatch_generation=1)
    record = _command_envelope(sessions, lane)

    first_ack = await publish_record(lane_broker.js, record)
    assert first_ack.duplicate is False
    duplicate_ack = await publish_record(lane_broker.js, record)
    assert duplicate_ack.duplicate is True
    assert duplicate_ack.message_id == first_ack.message_id == lane["command_message_id"]
    assert (
        await lane_broker.js.stream_info(COMMAND_STREAM)
    ).state.messages == 1, "one command, one copy in the stream"

    client = await _lane_client(lane_broker)
    original_ack = Msg.ack_sync
    deliveries: list = []
    effects: list = []
    stop = asyncio.Event()

    async def checked_ack(message, *, timeout):
        # The broker's own delivery counter is what this lane compares against
        # committed effects: a lost ACK plus the real reconnect redelivers the
        # same copy, and only committed durable state authorizes the ack.
        deliveries.append(message.metadata.num_delivered)
        if len(deliveries) == 1:
            await client.force_reconnect()
            raise NatsTimeoutError
        stop.set()
        return await original_ack(message, timeout=timeout)

    monkeypatch.setattr(Msg, "ack_sync", checked_ack)
    consumer = RunConsumer(
        client,
        concurrency=1,
        session_factory=sessions,
        worker_factory=_lane_worker_factory(sessions, effects, monkeypatch),
        fetch_timeout=0.2,
        retry_interval=0.02,
        progress_interval=0.05,
    )
    task = asyncio.create_task(consumer.run(stop))
    try:
        await asyncio.wait_for(task, 40)
        assert effects == [lane["run_id"]], "one worker execution, never two"
        assert deliveries == [1, 2], "the lost ack redelivers the same copy"
        assert consumer._checked_reconnect == client.stats["reconnects"]
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)
        await client.close()

    broker_delivery_count = len(deliveries)
    committed_effect_count = _effect_count(sessions, lane["run_id"])
    expected_unique_effect_count = 1
    assert broker_delivery_count > committed_effect_count, (
        "broker redelivery is observed while committed effects stay unique"
    )
    assert committed_effect_count == expected_unique_effect_count
    with sessions() as db:
        proof = db.get(MessageDisposition, lane["command_message_id"])
        assert proof is not None and proof.disposition == "completed", (
            "the settlement is one durable admission proof"
        )
        settled_run = db.get(Run, lane["run_id"])
        assert (settled_run.status, settled_run.ended_at is not None) == (
            "completed",
            True,
        ), "the origin reaches its terminal status once"
    assert (
        await lane_broker.js.consumer_info(COMMAND_STREAM, COMMAND_CONSUMER)
    ).num_ack_pending == 0, "the redelivery was settled, not left hanging"


async def test_stale_generation_cannot_claim_current_run(
    planning_pg, lane_broker
):
    """An obsolete dispatch generation is acked: it acquires nothing, spends
    nothing and leaves the current lease alone."""
    sessions = planning_pg.sessions
    lane = _planning_lane(sessions, dispatch_generation=1)
    record = _command_envelope(sessions, lane)
    await publish_record(lane_broker.js, record)

    # the lane's run advances past the generation this command carries: the
    # durable ledger now says generation 2 while the broker copy still says 1.
    with sessions() as db:
        job = db.query(RunJob).filter_by(run_id=lane["run_id"]).one()
        assert job.dispatch_generation == 1
        job.dispatch_generation = 2
        db.commit()

    subscription = await lane_broker.js.pull_subscribe_bind(
        stream=COMMAND_STREAM, consumer=COMMAND_CONSUMER
    )
    try:
        received = await subscription.fetch(1, timeout=2)
        assert received
        message = received[0]
        with sessions() as db:
            prepared = prepare_run_delivery(
                db,
                message.data,
                subject=message.subject,
                worker_id="stale-worker",
                lease_seconds=60,
            )
            assert prepared.disposition is not None
            assert (prepared.disposition.action, prepared.disposition.code) == (
                "ack",
                "obsolete_generation",
            ), "an obsolete generation acks without acquiring anything"
            assert prepared.decision.claim is None, "nothing was acquired"
        await message.ack()
    finally:
        await subscription.unsubscribe()

    assert _effect_count(sessions, lane["run_id"]) == 0
    with sessions() as db:
        current = db.get(Run, lane["run_id"])
        job = db.query(RunJob).filter_by(run_id=lane["run_id"]).one()
        assert (current.status, job.dispatch_generation) == ("queued", 2)
        assert (job.owner_id, job.lease_until, job.fence) == (None, None, 0), (
            "the current lease was never taken by a stale copy"
        )
        disposition_rows = (
            db.query(MessageDisposition)
            .filter_by(message_id=lane["command_message_id"])
            .all()
        )
        assert len(disposition_rows) == 1, (
            "the acked stale copy records its refusal, not an acquisition"
        )
        assert [(row.disposition, row.error_code) for row in disposition_rows] == [
            ("disposed", "obsolete_generation")
        ]


async def test_publish_commit_and_ack_crashes_converge(
    planning_pg, lane_broker, monkeypatch
):
    """A publish that lands, a commit that survives and an ack that never
    arrives leave ONE committed effect and ONE admission proof standing: the
    restarted delivery's decision is DEFERRED by the still-live lease
    (``claim_deferred``) and the ack of that deferred decision is accepted
    once - the test acks the fetched broker copy MANUALLY.

    Observed at the maintained doors under a fixture-driven worker: the test
    itself acquires via ``prepare_run_delivery``, commits through the
    maintained runner, and MANUALLY acks the fetched broker copy after the
    crash - maintained ``Worker.process_job`` scheduling is not exercised here
    (recorded OPEN below). The restarted delivery then settles WITHOUT
    duplication: its decision is deferred by the still-live lease
    (``claim_deferred``) and the ack of that deferred decision is accepted
    once. Lease-EXPIRY recovery (the lease expiring and a fresh take
    after the crash) is NOT exercised here: OPEN, owner 19G.
    """
    sessions = planning_pg.sessions
    lane = _planning_lane(sessions, dispatch_generation=1)
    claimed = claim_outbox_batch(
        sessions, limit=1, lease_seconds=300, outbox_id=lane["command_row_id"]
    )
    assert len(claimed) == 1, "the relay claimed the command for publication"
    record = claimed[0]
    ack = await publish_record(lane_broker.js, record)
    assert ack.duplicate is False

    # the worker acquired the delivery, committed its effect, and died before
    # the ACK: the transport's own settle records the lost puback, the row stays
    # unprocessed and the durable admission proof stays "claimed", never "completed".
    with sessions() as db:
        prepared = prepare_run_delivery(
            db,
            record.body,
            subject=record.subject,
            worker_id="crashing-worker",
            lease_seconds=600,
        )
        assert prepared.decision.kind == "claimed", prepared.code
        claim = prepared.decision.claim
    await _committed_model_effect(
        sessions, monkeypatch, run_id=lane["run_id"], fence=claim.fence
    )
    _settle_publication(
        sessions,
        record,
        error=NatsTimeoutError("lost puback after the crash"),
        now=datetime.now(UTC),
    )
    with sessions() as db:
        row = db.get(Outbox, lane["command_row_id"])
        assert row.processed_at is None, "the processed flag never arrived"
        assert row.publisher_claim_id is None, "the lost lease is handed back"
        assert row.publish_attempts == 1, "the publish landed and was counted once"
        assert row.last_error == "TimeoutError", "the lost puback is recorded"
        assert row.next_attempt_at is not None, "the row is due for its next attempt"
    assert _delivery_proofs(sessions, lane["command_message_id"]) == ["claimed"]

    # the restarted worker pulls the broker's pending copy and converges: it
    # finds the effect the dead worker committed and never funds a second one.
    subscription = await lane_broker.js.pull_subscribe_bind(
        stream=COMMAND_STREAM, consumer=COMMAND_CONSUMER
    )
    try:
        received = await subscription.fetch(1, timeout=3)
        assert received, "the broker still holds the copy the crash left pending"
        message = received[0]
        assert message.subject == record.subject
        assert message.data == record.body, "the same durable command identity"
        with sessions() as db:
            again = prepare_run_delivery(
                db,
                message.data,
                subject=message.subject,
                worker_id="restarted-worker",
                lease_seconds=60,
            )
            assert again.disposition is not None
            assert (again.disposition.action, again.disposition.code) == (
                "defer",
                "claim_deferred",
            ), "the live lease from the dead worker is honoured, not re-taken"
        await message.ack()
    finally:
        await subscription.unsubscribe()
    assert _effect_count(sessions, lane["run_id"]) == 1, "one committed effect, never two"


async def test_lost_final_answer_notice_is_recovered(planning_pg, lane_broker):
    """A final-answer notice whose puback never arrives is republished once.

    The notice is a durable Event plus its outbox intent on the events stream;
    the relay re-claims the unprocessed row and republishes the SAME message
    identity, so the final answer's identity survives and exactly one notice
    lands at the broker.
    """
    sessions = planning_pg.sessions
    lane = _planning_lane(sessions, dispatch_generation=1)
    with sessions() as db:
        final = Message(
            conversation_id=lane["conversation_id"],
            run_id=lane["run_id"],
            role="assistant",
            message_kind="final_answer",
            content="The observations are charted; the average is committed.",
        )
        db.add(final)
        db.flush()
        answer_identity = (final.id, final.content)
        event = append_event(
            db,
            lane["conversation_id"],
            lane["run_id"],
            "task.decision_resolved",
            {
                "schema_version": 1,
                "run_id": str(lane["run_id"]),
                "revision": 1,
                "request_id": str(uuid_module.uuid4()),
                "state": "answered",
            },
            actor_id=lane["user_id"],
        )
        db.flush()
        row_id = enqueue_event(db, event)
        db.flush()
        notice_row = db.get(Outbox, row_id)
        notice = relay._record_envelope(
            notice_row,
            db.get(MessageTransportState, 1),
            uuid_module.uuid4(),
            event=event,
            run=None,
            job=None,
        )
        notice_message_id = notice_row.message_id
        db.commit()

    first_claim = claim_outbox_batch(
        sessions, limit=1, lease_seconds=300, outbox_id=notice_row.id
    )
    assert len(first_claim) == 1, "the relay claimed the notice for publication"
    notice = first_claim[0]
    assert notice.message_id == notice_message_id
    first = await publish_record(lane_broker.js, notice)
    assert first.duplicate is False
    # the puback never arrived: the transport's own settle records the loss.
    assert _settle_publication(
        sessions,
        notice,
        error=NatsTimeoutError("lost puback"),
        now=datetime.now(UTC),
    )
    with sessions() as db:
        row = db.get(Outbox, notice_row.id)
        assert row.processed_at is None, "the flag never arrived"
        assert row.publish_attempts == 1, "the lost attempt is counted once"
        assert row.last_error == "TimeoutError", "the loss is recorded on the row"
        assert row.next_attempt_at is not None, "the retry is scheduled"

    # the clock advances past the scheduled retry: the relay re-claims the same
    # row and republishes the SAME message identity.
    later = datetime.now(UTC) + timedelta(seconds=30)
    reclaimed = claim_outbox_batch(
        sessions, limit=8, lease_seconds=300, outbox_id=notice_row.id, now=later
    )
    assert len(reclaimed) == 1, "the relay re-claimed the unprocessed notice"
    second = await publish_record(lane_broker.js, reclaimed[0])
    assert second.duplicate is True, "the same notice identity, never a second copy"
    assert second.message_id == notice_message_id
    assert _settle_publication(sessions, reclaimed[0], error=None, now=later)
    with sessions() as db:
        row = db.get(Outbox, notice_row.id)
        assert row.processed_at is not None, "the recovered notice is settled"
        assert row.publish_attempts == 2, "both publish attempts are durable"
        events = (
            db.query(Event)
            .filter_by(run_id=lane["run_id"], type="task.decision_resolved")
            .all()
        )
        assert len(events) == 1, "one notice in the durable ledger"
        answer = db.get(Message, answer_identity[0])
        assert (answer.id, answer.content) == answer_identity
    assert (
        await lane_broker.js.stream_info(EVENT_STREAM)
    ).state.messages == 1


async def test_wait_ack_and_successor_command_survive_restart(
    planning_pg, lane_broker
):
    """A durable wait parks, the maintained settle door answers ``ack``/``task_wait``
    as the ACK authority, the dead worker's open wait is ended by the maintained
    expiry door, and the successor command the task authorizes is claimed ONCE
    through the DIRECT ``claim_run`` door while its broker copy is observed
    fetched once and left UNACKED.

    Boundaries pinned here: the wait goes through the maintained ``park_task_wait``
    door and the successor claim through the DIRECT ``claim_run`` door -
    NOT through the fetched-message ``prepare_run_delivery``/ack path; the
    broker's copy of the successor is only observed fetched once and unacked
    (manual ack at the broker is not the maintained door here). Routing the
    successor's own delivery through ``prepare_run_delivery``/ack is NOT
    exercised - OPEN, owner 19G, as is maintained worker scheduling (recorded
    below).
    """
    sessions = planning_pg.sessions
    installation_id = _installation_id()
    # the maintained plan door mints the task at the worker claim's fence
    # (max(run, job) + 1): this lane seeds that same fence so the lease the
    # delivery takes below is the live one the parking transaction settles.
    lane = _planning_lane(sessions, dispatch_generation=1, task_fence=1)

    # the delivery this worker acquired, then the durable wait in its own
    # transaction: the wait releases the lease and the ACK authority follows.
    with sessions() as db:
        prepared = prepare_run_delivery(
            db,
            _command_envelope(sessions, lane).body,
            subject=_command_subject(installation_id),
            worker_id="parking-worker",
            lease_seconds=600,
        )
        assert prepared.decision.kind == "claimed", prepared.code
        claim = prepared.decision.claim
    lane_context = TaskExecutionContext.from_admitted(
        run_id=lane["run_id"],
        execution=ExecutionConfigV6.model_validate_json(lane["execution_json"]),
        task_id=lane["task_id"],
        plan_revision=lane["plan_revision"],
        plan_digest=lane["plan_digest"],
    )
    with sessions() as db:
        parked = park_task_wait(
            db,
            claim,
            kind="plan_confirmation",
            prompt="Approve the plan before the successor executes it?",
            now=datetime.now(UTC),
            context=lane_context,
        )
        db.commit()
    wait_decision = parked.pending_decision
    assert wait_decision is not None, "the parking transaction opened the wait"
    with sessions() as db:
        settled = settle_run_delivery(db, prepared.command, prepared.decision.claim)
        assert (settled.action, settled.code) == (
            "ack",
            "task_wait",
        ), "the durable parking transaction is the ACK authority"
        run = db.get(Run, lane["run_id"])
        job = db.query(RunJob).filter_by(run_id=lane["run_id"]).one()
        assert run.status == "waiting_plan"
        assert (job.owner_id, job.lease_until) == (None, None), (
            "the wait released its lease in the same transaction"
        )

    # the worker that owned the wait died: the maintained expiry door ends the
    # open wait, releases its lease and ends the run it fenced, so the task's
    # continuation allocates against a lane holding no open request.
    with sessions() as db:
        open_wait = db.query(TaskDecisionRecord).filter_by(task_id=lane["task_id"]).one()
        assert open_wait.state == "open", open_wait.state
        expired = expire_task_decisions(
            db,
            now=open_wait.expires_at + timedelta(minutes=1),
            batch_size=1,
        )
        assert expired == 1, "the dead worker's wait is expired by the maintained door"
        db.commit()
    with sessions() as db:
        origin = db.get(Run, lane["run_id"])
        parked_task = db.get(TaskRecord, lane["task_id"])
        assert (origin.status, origin.ended_at is not None) == ("timed_out", True)
        assert parked_task.status == "blocked", parked_task.status
        assert (
            db.query(MessageDisposition)
            .filter_by(message_id=lane["command_message_id"])
            .count()
            == 1
        ), "the origin command carries one admission proof, never one per delivery"

    # the successor this task authorizes, through the maintained decision door.
    with sessions() as db:
        request = prepare_continuation_request(
            db,
            task_id=lane["task_id"],
            originating_run_id=lane["run_id"],
            kind="execution_continuation",
            now=datetime.now(UTC),
        )
        db.commit()
    with sessions() as db:
        charge_revision = int(allowance_row(db, lane["task_id"]).revision)
    command = _successor_command(request, lane, sessions)
    with sessions() as db:
        result = apply_task_decision_v2(
            db,
            principal_id=lane["user_id"],
            task_id=lane["task_id"],
            command=command,
            now=datetime.now(UTC),
        )
        successor_run = db.get(Run, result.resuming_run_id)
        assert successor_run is not None
        successor_command = (
            db.query(Outbox)
            .filter_by(
                run_id=result.resuming_run_id,
                destination="command",
                type="run.execute",
            )
            .one()
        )
        successor_envelope = relay._record_envelope(
            successor_command,
            db.get(MessageTransportState, 1),
            uuid_module.uuid4(),
            event=None,
            run=successor_run,
            job=db.query(RunJob).filter_by(run_id=result.resuming_run_id).one(),
        )
        grant_row = db.get(TaskGrantRecord, result.grant_id)
        assert grant_row is not None
        db.commit()

    await publish_record(lane_broker.js, successor_envelope)
    inbox = await lane_broker.js.pull_subscribe_bind(
        stream=COMMAND_STREAM, consumer=COMMAND_CONSUMER
    )
    try:
        received = await inbox.fetch(1, timeout=2)
        assert received
        assert received[0].metadata.num_delivered == 1
    finally:
        await inbox.unsubscribe()

    # a restarted worker claims the successor command; its competitor does not.
    with sessions() as db:
        restarted = claim_run(
            db,
            run_id=result.resuming_run_id,
            generation=successor_command.dispatch_generation,
            epoch=successor_command.transport_epoch,
            worker_id="restarted-worker",
            lease_seconds=600,
        )
        assert restarted.kind == "claimed", restarted.code
        competing = claim_run(
            db,
            run_id=result.resuming_run_id,
            generation=successor_command.dispatch_generation,
            epoch=successor_command.transport_epoch,
            worker_id="another-worker",
            lease_seconds=600,
        )
        assert competing.kind != "claimed", "the successor command is claimed once"
        db.commit()

    with sessions() as db:
        successor_row = db.get(Outbox, successor_envelope.id)
        assert successor_row is not None
        assert (successor_row.message_id, successor_row.processed_at) == (
            successor_envelope.message_id,
            None,
        ), "the successor's broker copy carries its durable identity, unacked"
        successor_job = db.query(RunJob).filter_by(
            run_id=result.resuming_run_id
        ).one()
        assert (successor_job.owner_id, successor_job.dispatch_generation) == (
            "restarted-worker",
            successor_command.dispatch_generation,
        ), "the restarted worker holds the only lease for the successor"
        task = db.get(TaskRecord, lane["task_id"])
        assert task.status == "running", task.status
        grant_rows = db.query(TaskGrantRecord).filter_by(task_id=task.id).all()
        assert len(grant_rows) == 1, "one grant for the successor, never one per delivery"
        assert grant_rows[0].kind == "execution_continuation"
        assert grant_rows[0].state == "open"
        assert grant_rows[0].origin_run_id == lane["run_id"], (
            "the grant names the lane's own originating run"
        )
        assert grant_rows[0].id == result.grant_id, (
            "the result's grant is the ledger's, never a re-minted copy"
        )
        successor = db.get(Run, result.resuming_run_id)
        assert (successor.status, successor.graph_version) == ("running", 6)
        assert (
            successor.session_id,
            successor.project_id,
            successor.conversation_id,
        ) == (lane["session_id"], lane["project_id"], lane["conversation_id"])
        assert int(grant_rows[0].allowance_revision) == charge_revision + 1, (
            "the grant bumped the allowance ledger exactly once"
        )
        increments = json.loads(grant_rows[0].increments_json)
        assert sorted(increments) == ["generation_attempts", "model_turns"], (
            "the grant pins exactly the grant-bearing dimensions"
        )
        assert all(value >= 1 for value in increments.values()), (
            "the grant charges a positive allowance in each dimension"
        )
        charged = int(allowance_row(db, lane["task_id"]).revision)
        assert charged == charge_revision + 1, (
            "one grant, one ledger revision, never one per broker delivery"
        )
        assert int(result.allowance_revision) == charge_revision + 1


def _successor_command(request, lane, sessions) -> TaskDecisionCommandV2:
    """The command that spends the request this lane's ledger minted."""
    with sessions() as db:
        session_row = db.get(ConversationSession, lane["session_id"])
        allowance_revision = int(allowance_row(db, lane["task_id"]).revision)
    return TaskDecisionCommandV2(
        schema_version=2,
        client_request_id=uuid_module.uuid4(),
        request_id=request.request_id,
        session_id=session_row.id,
        epoch=session_row.epoch,
        task_id=lane["task_id"],
        originating_run_id=lane["run_id"],
        plan_revision=request.plan_revision,
        expected_digest=request.expected_digest,
        allowance_revision=allowance_revision,
        action="continue_execution",
    )
