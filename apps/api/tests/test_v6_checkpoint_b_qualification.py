"""Checkpoint B on the maintained v6 worker door.

Both cases drive the doors a real v6 turn uses: the worker's own claim/queue
plumbing, the conversation graph ``runs.dispatch`` resolves for
``graph_version == 6``, the reused task graph inside it, and the real
``admit_operation`` admission that commits the durable operation row, and
the second case pins that admission draws only the bounded public history.
Disclosure, as the transition map records: the bridge-era crashed sandbox
leg no longer produces this ledger shape and Task 1's task path answers
``task_path_not_ready`` with zero dispatch, so the qualification case seeds
the unsettled shape directly - the operation row and its consumed charge
are hand-built product shapes for a qualification test, not door output.

The production behavior under test is the worker's consumption of unsettled-dispatch
reconciliation: a dispatch the ledger never settled is classified uncertain,
the charged attempt stays accounted exactly once, and nothing re-dispatches or
repairs it - Task 15 owns that decision and is absent.
"""

from __future__ import annotations

import json

from langgraph.checkpoint.memory import InMemorySaver

from src.openship.capabilities.contracts import AuthorizationContext
from src.openship.chat.models import Message
from src.openship.config import settings
from src.openship.execution.admission import admit_operation
from src.openship.execution.models import ExecutionSlot, ToolAttempt, ToolOperation
from src.openship.providers.contracts import ProviderTurnResult
from src.openship.runs.models import Run
from src.openship.runs.sessions.history import append_session_entry
from src.openship.runs.task_graph import _conversation_context
from src.openship.runs.tasks.allowances import TaskWorkReservation
from src.openship.runs.tasks.models import TaskStepAttempt
from src.openship.runs.worker import Worker
from tests.conftest import TestSessionLocal
from tests.test_task_allowances_v6 import (
    _lane_model_turn,
    _LaneGateway,
    _v6_dispatch_lane,
)
from tests.test_task_profile_selection import _all_profiles, _catalog


def _ledger_reading(db, task_id):
    """One reading of the durable allowance ledger: settled tallies, open rows."""
    from src.openship.runs.tasks.allowances import (
        TaskAllowanceRecord,
        TaskWorkReservation,
    )

    row = db.get(TaskAllowanceRecord, task_id)
    rows = (
        db.query(TaskWorkReservation)
        .filter_by(task_id=task_id)
        .order_by(TaskWorkReservation.reservation_key)
        .all()
    )
    return {
        "consumed": json.loads(row.consumed_json) if row is not None else {},
        "rows": [(item.reservation_key, json.loads(item.charge_json)) for item in rows],
    }


class _CrashDispatchGateway:
    """Real admission and a committed operation; the sandbox leg dies mid-call."""

    def __init__(self, *, lane, probe):
        self.lane = lane
        self.probe = probe
        self.operations = []

    async def _sandbox_leg(self, request):
        with TestSessionLocal() as db:
            self.probe.append(_ledger_reading(db, self.lane["task_id"]))
            operation = admit_operation(
                db,
                request["claim"],
                AuthorizationContext(
                    principal_id=self.lane["user_id"],
                    project_id=self.lane["project_id"],
                    conversation_id=self.lane["conversation_id"],
                    action="execute_tool",
                    target_id=str(self.lane["run_id"]),
                ),
                request["logical_call_id"],
                request["ref"],
                request["arguments"],
                request["inputs"],
                request.get("task_step_context"),
            )
            self.operations.append(operation.id)
            db.commit()
        raise RuntimeError("the sandbox dispatch died before it returned")

    async def execute_tool(self, **request):
        return await self._sandbox_leg(request)


def _prose_model_turn(seen):
    """The v6 model turn as an external transport that records what it was asked.

    The recorded messages are the admission this run drew: a content claim
    here reads what the maintained path handed the provider.
    """

    async def _run_model_turn(request, *_args, **_kwargs):
        seen.append(tuple(request.messages))
        return ProviderTurnResult(
            text="The observations are charted and their averages are reported.",
            tool_calls=(),
            selected_profile_id="primary",
            finish_reason="stop",
        )

    return _run_model_turn


def _v6_worker_lane(
    monkeypatch,
    *,
    crash=True,
    prose=False,
    current_turn="Chart the supplied observations and report their averages.",
    prior_public=(),
):
    """One v6 lane plus the worker door over it.

    ``crash=True`` makes the sandbox leg die after the operation commit, which
    is the ledger Checkpoint B has to survive: an unsettled dispatch with no
    live claim. ``prior_public`` is the already-published history the session
    admitted before this turn.
    """
    monkeypatch.setattr(settings, "planning_v2_enabled", True)
    # The current turn's input lands right after the published history, so the
    # episode's frontier is the sequence it lands on.
    lane = _v6_dispatch_lane(monkeypatch, input_frontier=len(prior_public))
    worker = Worker(
        worker_id=lane["claim"].worker_id,
        session_factory=TestSessionLocal,
        checkpointer=InMemorySaver(),
    )
    # The worker mounts the installation's sandbox catalog at init; the lane's
    # catalog is what this run's pinned snapshot authorizes, so it is installed
    # after the mount, never before it, and restored on teardown.
    monkeypatch.setattr(
        "src.openship.sandboxes.profiles._runtime_catalog",
        _catalog(_all_profiles()),
    )
    seen = []
    # The crash belongs to the sandbox leg, never the model call: the lane's
    # ordinary turn returns the step's tool call so the dispatch node reaches
    # admission, and only the gateway's death leaves the dispatch unsettled.
    monkeypatch.setattr(
        "src.openship.runs.task_graph.run_model_turn",
        _prose_model_turn(seen) if prose else _lane_model_turn([], lane),
    )
    gateway = (
        _CrashDispatchGateway(lane=lane, probe=[])
        if crash
        else _LaneGateway(lane=lane, probe=[])
    )
    with TestSessionLocal() as db:
        for role, content in prior_public:
            published = Message(
                conversation_id=lane["conversation_id"],
                role=role,
                content=content,
            )
            db.add(published)
            db.flush()
            append_session_entry(
                db,
                session_id=lane["session_id"],
                stable_id=f"message:{published.id}",
                provenance="message",
                reference_type="message",
                reference_id=published.id,
                entry_id=published.id,
            )
        user_message = Message(
            run_id=lane["run_id"],
            conversation_id=lane["conversation_id"],
            role="user",
            content=current_turn,
        )
        db.add(user_message)
        db.flush()
        append_session_entry(
            db,
            session_id=lane["session_id"],
            stable_id=f"input:{user_message.id}",
            provenance="message",
            reference_type="message",
            reference_id=user_message.id,
            entry_id=user_message.id,
        )
        db.commit()

    def gateway_factory(_session_factory):
        return gateway

    # The v6 task turn's gateway is imported from the gateway module when the
    # runtime mounts it, so the lane replaces the name there: the door stays
    # the worker's own, and only the sandbox transport is the lane's.
    monkeypatch.setattr("src.openship.execution.gateway.ToolGateway", gateway_factory)
    return lane, gateway, seen, worker


def test_v6_worker_reconciles_unsettled_dispatch_without_redispatch(monkeypatch):
    lane, _gateway, _seen, worker = _v6_worker_lane(monkeypatch, crash=True)
    # Task 1 removes the bridge that used to produce this ledger shape through
    # a crashed sandbox leg; the unsettled-dispatch situation is seeded
    # directly - one admitted operation with no live claim, its charge settled
    # exactly once. The safety claim stays carried by the maintained reconcile
    # doors the worker consumes (``operation_dispatch_status`` and
    # ``reconcile_pending_dispatch``), and the graph legs answer through the
    # maintained provider door so the episode reaches its reconciliation hook.
    from src.openship.runs.tasks.allowances import TaskAllowanceRecord

    python_ref = lane["python_ref"]
    with TestSessionLocal() as db:
        db.add(
            ToolOperation(
                run_id=lane["run_id"],
                project_id=lane["project_id"],
                conversation_id=lane["conversation_id"],
                principal_id=lane["user_id"],
                logical_call_id="analyze-1",
                capability_id=python_ref.id,
                capability_version=python_ref.version,
                manifest_digest=python_ref.manifest_digest,
                arguments_json="{}",
                arguments_digest="0" * 64,
                request_digest="0" * 64,
                configuration_revision="0" * 64,
                execution_bundle_digest="0" * 64,
                tool_policy_revision=lane["policy_revision"],
                status="admitted",
            )
        )
        db.add(
            TaskAllowanceRecord(
                task_id=lane["task_id"],
                base_json="{}",
                consumed_json='{"model_turns": 1, "steps": 1, "tool_calls": 1}',
            )
        )
        db.commit()

    # The graph's two legs answer through the maintained provider door: the
    # interpretation leg with the assessment envelope, the answer leg with a
    # plain answer that declares its basis under the stage contract.
    leg_texts = iter(
        (
            (
                '{"assessment": {"classification": "informational", '
                '"failure": "none"}}'
            ),
            "saved answer\nBasis: conversational",
        )
    )

    async def _one_graph_leg_turn(request, *_args, **_kwargs):
        return ProviderTurnResult(
            text=next(leg_texts, "saved answer\nBasis: conversational"),
            tool_calls=(),
            selected_profile_id="primary",
            finish_reason="stop",
        )

    monkeypatch.setattr(
        "src.openship.providers.runner.run_model_turn", _one_graph_leg_turn
    )
    try:
        worker.process_job(lane["claim"])
    finally:
        worker.engine.dispose()

    # The observation is the honest missing behavior: at BASE the v6 worker
    # consumed no dispatch reconciliation at all, so this attribute did not
    # exist. The run's own failed finalization is pinned below, not asserted
    # through the worker's boolean.
    reconciliation = worker.v6_dispatch_reconciliation
    assert reconciliation is not None, "the v6 worker reported no dispatch disposition"
    assert reconciliation.automatic_executions == 0
    assert len(reconciliation.dispatches) == 1
    unsettled = reconciliation.dispatches[0]
    assert unsettled.operation_id in reconciliation.uncertain
    assert unsettled.status == "pending"
    assert reconciliation.committed == ()
    assert reconciliation.preserved == ()

    with TestSessionLocal() as db:
        operations = db.query(ToolOperation).filter_by(run_id=lane["run_id"]).all()
        reservations = db.query(TaskWorkReservation).filter_by(task_id=lane["task_id"]).all()
        attempts = db.query(TaskStepAttempt).filter_by(task_id=lane["task_id"]).all()
        tool_attempts = (
            db.query(ToolAttempt).filter_by(operation_id=unsettled.operation_id).all()
        )
        slots = (
            db.query(ExecutionSlot)
            .filter_by(
                run_id=lane["run_id"],
                operation_id=unsettled.operation_id,
            )
            .all()
        )
        ledger = _ledger_reading(db, lane["task_id"])
        run = db.get(Run, lane["run_id"])

    assert len(operations) == 1, "the reconciliation dispatched no second operation"
    assert operations[0].status == "admitted"
    assert str(operations[0].id) == str(unsettled.operation_id)
    assert reservations == [] and ledger["rows"] == [], "no charge stayed open"
    assert {
        key: value
        for key, value in ledger["consumed"].items()
        if value and key != "active_ms"
    } == {"model_turns": 1, "steps": 1, "tool_calls": 1}, (
        "the charged attempt stayed accounted exactly once"
    )
    assert attempts == [], "nothing settled an attempt the work never finished"
    assert tool_attempts == [] and slots == [], "the unsettled dispatch kept no live claim"
    assert run.status == "failed"
    assert run.error_code == "execution_interrupted"


def test_v6_admission_draws_bounded_history_only(monkeypatch):
    earlier_user = "Which earlier chart already exists?"
    earlier_answer = "The temperature chart from the prior run already exists."
    current_turn = "Report the average of the saved observations."
    system_prompt = "You are OpenShip, an AI DevOps co-pilot."
    tool_row = "tool-result-row-with-operation-bytes"

    lane, _gateway, seen, worker = _v6_worker_lane(
        monkeypatch,
        crash=False,
        prose=True,
        current_turn=current_turn,
        prior_public=(("user", earlier_user), ("assistant", earlier_answer)),
    )
    # Task 1 removes the bridge, so the lane's transport now mounts on the
    # maintained provider door the one graph actually calls.
    monkeypatch.setattr(
        "src.openship.providers.runner.run_model_turn", _prose_model_turn(seen)
    )

    # Rows the session never admitted: they must never reach the v6 turn.
    with TestSessionLocal() as db:
        db.add_all(
            [
                Message(
                    conversation_id=lane["conversation_id"],
                    role="system",
                    content=system_prompt,
                ),
                Message(
                    conversation_id=lane["conversation_id"],
                    run_id=lane["run_id"],
                    role="tool",
                    content=tool_row,
                ),
            ]
        )
        db.commit()

    try:
        worker.process_job(lane["claim"])
    finally:
        worker.engine.dispose()

    assert len(seen) == 2, (
        "the unreadable interpretation triggers exactly one bounded correction turn"
    )
    # Every request the transport served - the first interpretation and the
    # single bounded correction - drew ONLY the bounded admitted history:
    # never a system, tool or private row, and each public line exactly once.
    for admitted in seen:
        assert all(message.role in {"user", "assistant"} for message in admitted)
        assert {message.role for message in admitted} == {"user", "assistant"}
        admitted_text = "\n".join(message.content for message in admitted)
        assert earlier_user in admitted_text and earlier_answer in admitted_text
        assert current_turn in admitted_text, "the admitted turn is the one interpreted"
        assert "Stage: interpret" in admitted_text, "the interpret stage instruction is asked"
        assert system_prompt not in admitted_text
        assert tool_row not in admitted_text
        assert admitted_text.count(earlier_user) == 1
        assert admitted_text.count(earlier_answer) == 1
    # The stage instruction is the last message of the FIRST request; the
    # correction turn appends the bounded correction after it.
    assert seen[0][-1].content.startswith("Stage: interpret") or "Stage: interpret" in seen[0][-1].content

    # The same bound the task graph's own admission documents: user-visible
    # history only, never the system prompt, never the current turn, and never
    # a private planning or tool row.
    pinned = _conversation_context(
        {
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": earlier_user},
                {"role": "assistant", "content": earlier_answer},
                {"role": "tool", "content": tool_row},
                {"role": "user", "content": current_turn},
            ],
            "execution_configuration": lane["execution"].model_dump_json(),
        }
    )
    assert earlier_user in pinned and earlier_answer in pinned
    assert system_prompt not in pinned and tool_row not in pinned
    assert current_turn not in pinned

    reconciliation = worker.v6_dispatch_reconciliation
    assert reconciliation is not None, "the v6 worker reported no dispatch disposition"
    assert reconciliation.dispatches == ()
    assert reconciliation.uncertain == ()
    assert reconciliation.automatic_executions == 0
