"""Consume the recorded task successor exactly once: the Task 16A handoff door.

``admit_task_successor`` reads what Task 15D's consumption already recorded -
the schema-2 ``TaskDecisionRecord`` row with its ``resuming_run_id``, the
``TaskRunBinding`` lineage row, the queued v6 ``Run`` with its job and its
single command outbox intent - and admits that unique successor to one
dispatch claim. It creates nothing and mutates nothing except one
idempotent configuration pin: the lane's CURRENT pinned execution
configuration - the decision's origin run's own
``Run.execution_configuration``, decoded through the maintained contract
(``decode_execution_config``, the same decode the worker re-runs on claim)
- is copied FLAT into the successor's NULL
``Run.execution_configuration`` ("not recorded" until pinned), re-serialized
exactly as the maintained writers do, so the successor's recorded policy
round-trips through the maintained decode. When the lane fixture carries
no recorded configuration there is nothing to pin and the successor stays
NULL - the honest NULL choice. Re-admission with the same lane
configuration is a no-op; a lane configuration that moved against an
already-pinned successor - or a recorded policy the maintained decode
cannot read (superseded or unreadable: claim would decode a policy nobody
can support) - refuses with ``policy_change_before_claim`` and dispatches
nothing. Both crash orders - decision committed but origin finalization
lost, checkpoint written but cursor swap lost before commit - converge to
the SAME recorded Run with grants, runs and outbox intents unmoved. Prior
runs' recorded snapshots are never touched. Refusals reuse the maintained
code-bearing family of the decision surface (``TaskDecisionError`` from
v6_decisions.py, the same TaskStateError-style shape) with the handoff
codes the spec pins: ``successor_missing``, ``scope_mismatch``,
``successor_started``, ``successor_unbound``, ``successor_outbox_lost`` and
``policy_change_before_claim``. The caller owns the commit boundary; the
session-resume reconciler arrives with Task 16C.
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.orm import Session

from ...capabilities.contracts import decode_execution_config
from ..models import Outbox, Run
from ..sessions.models import ConversationSession
from .models import TaskDecisionRecord, TaskRecord, TaskRunBinding
from .v6_decisions import TaskDecisionError


def admit_task_successor(
    db: Session,
    *,
    decision_id: UUID,
    task_id: UUID,
    principal_id: UUID,
) -> Run:
    """Admit the decision's unique recorded successor, once, for one claim.

    The successor is what 15D recorded: ``task_decisions[decision_id].resuming_run_id``
    must name a ``Run`` that is queued (an already-started or terminal one is
    spoken for), bound to the SAME task via ``TaskRunBinding`` (never bound
    elsewhere), on the decision's own persisted session identity - which
    carries the epoch both runs share - and distinct from the terminal origin
    the decision belongs to. A broken successor shape refuses with its pinned
    code and mutates nothing. Admission is non-mutating EXCEPT the one
    idempotent pin: with the successor's configuration unrecorded, the lane's
    current pinned execution configuration (the decision origin's own
    ``execution_configuration``, FLAT through the maintained decode - or NULL,
    "not recorded", when the lane carries none) is written into it; with it
    already pinned, an equal lane configuration is a no-op and a moved one -
    or a recorded policy the maintained decode cannot read - refuses with
    ``policy_change_before_claim``: the successor keeps the policy it was
    recorded under, and no prior run's snapshot is touched. Re-admission
    revalidates and returns the same Run: grants, runs and outbox intents
    never move, so crash replays of either crash order converge here.
    """
    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        raise TaskDecisionError(
            "scope_mismatch", "only a durable v6 task can own a successor claim"
        )
    decision = db.get(TaskDecisionRecord, decision_id)
    if decision is None or decision.schema_version != 2:
        raise TaskDecisionError(
            "successor_missing", "no v6 decision row carries that decision id"
        )
    if decision.task_id != task_id:
        raise TaskDecisionError(
            "scope_mismatch", "the decision belongs to another task"
        )
    if principal_id != task.initiator_id or decision.actor_id != principal_id:
        raise TaskDecisionError(
            "scope_mismatch",
            "the principal is not the one the decision records for this task",
        )
    if decision.resuming_run_id is None:
        raise TaskDecisionError(
            "successor_missing", "the decision records no resuming successor run"
        )
    successor = db.get(Run, decision.resuming_run_id)
    if successor is None:
        raise TaskDecisionError(
            "successor_missing", "the recorded successor run no longer exists"
        )
    origin = db.get(Run, decision.run_id)
    if origin is None:
        raise TaskDecisionError(
            "successor_unbound",
            "the decision's terminal origin run is no longer recorded",
        )
    if successor.id == origin.id:
        raise TaskDecisionError(
            "successor_unbound",
            "the recorded successor must be distinct from the terminal origin",
        )
    if successor.status != "queued":
        raise TaskDecisionError(
            "successor_started",
            f"the recorded successor already reads {successor.status}",
        )
    binding = db.query(TaskRunBinding).filter_by(run_id=successor.id).one_or_none()
    if binding is None or binding.task_id != task_id:
        raise TaskDecisionError(
            "successor_unbound",
            "the successor is not bound to this task's run lineage",
        )
    session = (
        db.get(ConversationSession, origin.session_id)
        if origin.session_id is not None
        else None
    )
    if session is None or successor.session_id != session.id:
        raise TaskDecisionError(
            "successor_unbound",
            "the successor must continue the decision's own session identity",
        )
    command_intents = (
        db.query(Outbox)
        .filter(Outbox.destination == "command", Outbox.run_id == successor.id)
        .all()
    )
    if not command_intents or all(
        row.processed_at is not None for row in command_intents
    ):
        raise TaskDecisionError(
            "successor_outbox_lost",
            "the successor's command outbox intent is absent or consumed away",
        )

    current = (
        decode_execution_config(origin.execution_configuration)
        if origin.execution_configuration is not None
        else None
    )
    if successor.execution_configuration is None:
        if current is not None:
            # The one pin write, FLAT and contract-shaped: the lane's
            # current pinned execution configuration copied through the
            # maintained decode and re-serialized as the maintained writers
            # do, so decode_execution_config - the worker's claim decode -
            # round-trips this payload exactly.
            successor.execution_configuration = current.model_dump_json()
            db.flush()
        # else: the lane fixture carries no recorded configuration - nothing
        # to pin, the successor stays NULL ("not recorded"), the honest NULL
        # choice; the comparison below still refuses if the successor ever
        # held a pinned policy this lane no longer records.
    else:
        try:
            recorded = decode_execution_config(successor.execution_configuration)
        except ValueError as unreadable:
            # Honest mapping: an unreadable or unsupported recorded policy is
            # indistinguishable, for the claim, from a superseded one - both
            # must block and dispatch nothing - so the maintained decode
            # failure carries the pinned policy code rather than an invented
            # seventh code.
            raise TaskDecisionError(
                "policy_change_before_claim",
                "the successor configuration is unreadable or unsupported",
            ) from unreadable
        if current is None or recorded.model_dump() != current.model_dump():
            raise TaskDecisionError(
                "policy_change_before_claim",
                "the lane configuration moved against the successor's pinned one",
            )
    return successor
