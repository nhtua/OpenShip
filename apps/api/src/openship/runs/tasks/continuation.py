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
``policy_change_before_claim`` and dispatches nothing. D10 (Task 6) widens
the pin to the lane's MODEL configuration beside its execution configuration
(the successor inherits the origin's pinned model policy so a claim never
reads NULL, and a moved one is the same pinned refusal), keeps the pinned
context rooted at the task's own run, and admits only a lane the runtime can
claim: the conversation's own agent runtime, the runtime's state version, a
session that is neither blocked nor archived, and an unarchived
Conversation and Project. ``reconcile_session_resume`` lands here
with Task 16C: the session-resume reconciler swaps the terminal origin's
cursor for the successor's under live owner authority, persisting the
wait cursor's ``SessionCheckpointReceipt`` (maintained encoding) BEFORE
the swap finalizes the origin, and writes the durable ``expired`` state
on past-expiry OPEN schema-2 requests. The caller owns the commit
boundary. Task 16D lands the wait-to-END disposition beside it:
``reconcile_wait_to_end`` settles a RESOLVED stop or a past-expiry request
to END - one deterministic ``task-wait-to-end:{task}`` receipt under live
authority, the parked wait's run settling forward once through its terminal
word - while a still-open request refuses rather than auto-resolving, and a
recorded successor COMPOSES through 16C's reconciler; it grants nothing and
charges nothing.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.orm import Session

from ...capabilities.contracts import canonical_digest, decode_execution_config
from ...chat.models import Conversation
from ...events.schemas import (
    SessionUpdatedEvent,
    TaskContinuationRequestedEvent,
    TaskContinuedEvent,
)
from ...events.service import append_schema2_event
from ...workspace.models import Project
from ..models import Event, Outbox, Run, RunJob
from ..sessions.eligibility import RUNTIME_GENERATION, STATE_VERSION
from ..sessions.models import ConversationSession, SessionCheckpointReceipt
from ..sessions.ownership import SessionOwner
from ..sessions.projections import project_session_summary
from ..sessions.state import ExecutionCursor
from .models import TaskDecisionRecord, TaskRecord, TaskRunBinding
from .state import TERMINAL_RUN_STATUSES
from .v6_decisions import CONSUMED_STATE, TaskDecisionError
from .v6_projections import project_task_summary_v2


def _as_utc(value: datetime) -> datetime:
    """One stamp as an aware UTC datetime (SQLite hands naive ones back)."""
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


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
    if successor.status != "queued":
        raise TaskDecisionError(
            "successor_started",
            f"the recorded successor already reads {successor.status}",
        )
    binding = db.query(TaskRunBinding).filter_by(run_id=successor.id).one_or_none()
    if (binding is None and successor.id != task.run_id) or (
        binding is not None and binding.task_id != task_id
    ):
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
    # D10: an admission only serves a lane the runtime can actually claim. The
    # eligibility door's own vocabulary decides - a session on another agent
    # runtime, at another state version, or settled blocked/archived holds no
    # claim authority, and an archived lane reaches nothing - so the refusal
    # reuses the decision surface's pinned codes and writes nothing.
    if session.state_version != STATE_VERSION:
        raise TaskDecisionError(
            "scope_mismatch",
            f"the session reads state version {session.state_version}, not the runtime's {STATE_VERSION}",
        )
    if session.status in {"blocked", "archived"}:
        raise TaskDecisionError(
            "scope_mismatch",
            f"the session reads {session.status}: it carries no claim authority",
        )
    conversation = db.get(Conversation, task.conversation_id)
    if conversation is None or conversation.archived_at is not None:
        raise TaskDecisionError(
            "conversation_archived",
            "the task's conversation is archived or gone: the successor would reach nothing",
        )
    if conversation.agent_runtime != RUNTIME_GENERATION:
        raise TaskDecisionError(
            "scope_mismatch",
            "the conversation runs another agent runtime: this admission serves none of it",
        )
    project = db.get(Project, task.project_id)
    if project is None or project.archived_at is not None:
        raise TaskDecisionError(
            "project_archived",
            "the task's project is archived or gone: the successor would reach nothing",
        )
    command_intents = (
        db.query(Outbox)
        .filter(Outbox.destination == "command", Outbox.run_id == successor.id)
        .all()
    )
    origin_job = db.query(RunJob).filter_by(run_id=successor.id).one_or_none()
    if origin_job is not None and any(
        row.dispatch_generation is not None for row in command_intents
    ):
        command_intents = [
            row
            for row in command_intents
            if row.dispatch_generation == origin_job.dispatch_generation
        ]
    if not command_intents or all(
        row.processed_at is not None for row in command_intents
    ):
        raise TaskDecisionError(
            "successor_outbox_lost",
            "the successor's command outbox intent is absent or consumed away",
        )

    try:
        current = (
            decode_execution_config(origin.execution_configuration)
            if origin.execution_configuration is not None
            else None
        )
    except (ValueError, TypeError) as unreadable:
        # MIN-3 carried seam (the ORIGIN twin of the successor mapping below):
        # an unreadable lane configuration is indistinguishable, for the
        # claim, from a superseded one - the worker's claim decode cannot
        # support it either - so the maintained decode failure carries the
        # pinned policy code rather than an invented seventh code, and the
        # admission writes nothing.
        raise TaskDecisionError(
            "policy_change_before_claim",
            "the lane configuration is unreadable or unsupported",
        ) from unreadable
    # D10: the successor carries the lane's pinned MODEL policy beside its
    # execution configuration - the claim decodes both, so a model
    # configuration that moved against an already-pinned successor is the same
    # pinned ``policy_change_before_claim`` refusal and dispatches nothing, and
    # a successor recorded without one inherits the origin's own pinned
    # configuration so the next claim never reads NULL.
    # shortcut: a lane that pins no model configuration at all leaves the
    # successor NULL (the honest "not recorded" choice), upgraded once the
    # maintained writers start pinning one on every v6 run.
    if (
        successor.model_configuration is not None
        and successor.model_configuration != origin.model_configuration
    ):
        raise TaskDecisionError(
            "policy_change_before_claim",
            "the lane's model configuration moved against the successor's pinned one",
        )
    if successor.model_configuration is None and origin.model_configuration is not None:
        successor.model_configuration = origin.model_configuration
        db.flush()

    if successor.execution_configuration is None:
        if current is not None:
            # D10: the successor keeps the TASK's root, never the adopting
            # origin's own id - the maintained idempotency, ``state.py`` and
            # ``task_context.py`` readers key the pinned context on
            # ``root_run_id == task.run_id``, so a successor adopted further
            # down the lineage re-pins the root instead of drifting it.
            if current.task_context.root_run_id != task.run_id:
                current = current.model_copy(
                    update={
                        "task_context": current.task_context.model_copy(
                            update={"root_run_id": task.run_id}
                        )
                    }
                )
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
        except (ValueError, TypeError) as unreadable:
            # Honest mapping: an unreadable or unsupported recorded policy is
            # indistinguishable, for the claim, from a superseded one - both
            # must block and dispatch nothing - so the maintained decode
            # failure carries the pinned policy code rather than an invented
            # seventh code. TypeError is the maintained decoder's fail-closed
            # verdict on a valid-JSON payload that is not an object at all
            # (_json_object in capabilities/contracts.py raises it): the same
            # "nobody can support this policy" fact, folded in 16C.
            raise TaskDecisionError(
                "policy_change_before_claim",
                "the successor configuration is unreadable or unsupported",
            ) from unreadable
        if current is None or recorded.model_dump() != current.model_dump():
            raise TaskDecisionError(
                "policy_change_before_claim",
                "the lane configuration moved against the successor's pinned one",
            )
    # Parent §208 emission (spec D2, amendment 9ec1655): an admission SUCCESS
    # mints the lane's ``task.continuation_requested`` moment in this same
    # transaction, its payload being the ONE shared projection of the durable
    # state the admission just settled. Refusal paths raised above mint
    # nothing - authority-before-write extends to event rows. The emission is
    # idempotent against the ledger, matching 16A's own contract ("re-admission
    # revalidates and returns the same Run ... crash replays converge here"):
    # a post-persist re-admission is not a second REAL moment - the lane's
    # event rows already carry it - while a crash replay that rolled the whole
    # transaction back (its event row with it) lands EXACTLY one row.
    landed = (
        db.query(Event)
        .filter(
            Event.conversation_id == task.conversation_id,
            Event.type == "task.continuation_requested",
            Event.run_id == successor.id,
        )
        .count()
    )
    if landed == 0:
        append_schema2_event(
            db,
            conversation_id=task.conversation_id,
            run_id=successor.id,
            event_type="task.continuation_requested",
            envelope=TaskContinuationRequestedEvent(
                schema_version=2,
                task=project_task_summary_v2(db, task_id=task.id),
            ),
            actor_id=decision.actor_id or task.initiator_id,
        )
    return successor


def reconcile_session_resume(
    db: Session,
    *,
    owner: SessionOwner,
    decision_id: UUID,
) -> ExecutionCursor:
    """Swap the terminal origin's cursor for the successor's, under live authority.

    (a) The decision must name a settled pair: its origin run already reads a
    TERMINAL status (an unsettled origin has no finalized cursor to replace -
    reconciliation names no successor at this moment yet, the pinned
    ``successor_missing`` vocabulary). (b) Authority is checked BEFORE
    admission and BEFORE any write: the injected owner token must EQUAL the
    freshly-read persisted ``(session, epoch, owner_run, owner_fence)`` - the
    maintained ``acquire_session_owner`` identity rule - so a stale token
    from a moved lane or a forged tuple refuses with ``scope_mismatch`` and
    NOTHING is flushed (no config pin, no receipt, no head move). Only then
    does the recorded successor pass 16A's admission in full (membership,
    bindings and the idempotent pin delegate to it rather than restating it).
    Then P4 first, P6 alongside: an OPEN schema-2 request of the
    task past wall-clock expiry gets the durable ``state='expired'`` write
    (the legacy ``ck_task_decisions_state`` CHECK already admits it - no
    widening - and the maintained ``_request_view`` then projects
    ``expired`` truthfully, closing the M7 gap at this surface; the lazy
    apply-side 410 refusal is untouched and never writes it). The wait
    cursor's ``SessionCheckpointReceipt`` - maintained encoding: empty
    ``write_digest``, payload digest in ``checkpoint_digest``, ``accepted_head_id``
    naming the receipt, parent the accepted head - is persisted BEFORE the
    cursor swap finalizes the origin, and the session's accepted head moves
    onto the successor cursor. A crash between the checkpoint write and the
    swap converges on replay: the recorded receipt governs, exactly one
    lands, and the SAME successor cursor comes back. The origin itself never
    reopens: its terminal status and attempt/fence/usage counters stay where
    the handoff recorded them.
    """
    decision = db.get(TaskDecisionRecord, decision_id)
    if decision is None or decision.schema_version != 2:
        raise TaskDecisionError(
            "successor_missing", "no v6 decision row carries that decision id"
        )
    task = db.get(TaskRecord, decision.task_id)
    if task is None or task.graph_version != 6:
        raise TaskDecisionError(
            "scope_mismatch", "the decision's task is not a durable v6 task"
        )
    origin = db.get(Run, decision.run_id)
    if origin is None:
        raise TaskDecisionError(
            "successor_unbound",
            "the decision's terminal origin run is no longer recorded",
        )
    allowed_origin_statuses = (
        TERMINAL_RUN_STATUSES | {"queued", "running"}
        if decision.resuming_run_id == origin.id
        else TERMINAL_RUN_STATUSES
    )
    if origin.status not in allowed_origin_statuses:
        raise TaskDecisionError(
            "successor_missing",
            "the decision's origin has not settled terminal yet: no successor "
            "cursor can be adopted before the origin finalizes",
        )
    session = db.get(ConversationSession, origin.session_id)
    if session is None:
        raise TaskDecisionError(
            "successor_unbound", "the decision's session identity is no longer recorded"
        )
    if session.owner_run_id is None:
        raise TaskDecisionError(
            "scope_mismatch", "the session carries no live execution authority"
        )
    live_owner = SessionOwner(
        session.id, session.epoch, session.owner_run_id, session.owner_fence
    )
    if owner != live_owner:
        raise TaskDecisionError(
            "scope_mismatch",
            "the injected owner is not the live session authority at its current fence",
        )
    # Authority first (I1): nothing - not even 16A's idempotent config pin -
    # is flushed until the injected owner EQUALS the freshly-read live
    # authority, so a stale or forged token refuses with a clean lane.
    successor = admit_task_successor(
        db,
        decision_id=decision_id,
        task_id=task.id,
        principal_id=decision.actor_id or task.initiator_id,
    )

    open_request = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task.id, state="open")
        .filter(TaskDecisionRecord.schema_version == 2)
        .one_or_none()
    )
    if open_request is not None and _as_utc(open_request.expires_at) < datetime.now(
        UTC
    ):
        # P6 closes the M7 gap: only authority-bearing reconciliation writes
        # the durable expired state on a past-expiry OPEN row; apply's lazy
        # 410 refusal (v6_decisions.py, byte-unchanged) refuses without
        # touching the ledger, and this is the vocabulary's own word - the
        # legacy CHECK already admits it.
        open_request.state = "expired"
        db.flush()

    wait_cursor = ExecutionCursor(
        run_id=origin.id,
        task_id=task.id,
        stage="wait",
        stage_key=None,
        decision_id=decision_id,
    )
    cursor = ExecutionCursor(
        run_id=successor.id,
        task_id=task.id,
        stage="answer",
        stage_key=None,
        decision_id=decision_id,
    )
    checkpoint_id = f"task-resume:{decision_id}"
    checkpoint_digest = canonical_digest(wait_cursor.model_dump(mode="json"))
    # The durable UNIQUE key of a receipt is (session, parent, checkpoint_id,
    # write_digest) (039 uq_session_checkpoint_receipt_identity), so the
    # (session, checkpoint_id, '') triple alone is NOT unique: the prior read
    # is an ALL read so a second recorded wait-cursor receipt for this
    # deterministic checkpoint_id cannot raise MultipleResultsFound. Several
    # priors disagree about the parent chain - a durable ledger collision
    # carried by the pinned policy code, never an unclassified escape. That
    # multiplicity stays unpinned in tests on record: honest seeding would
    # need the session head moved to another accepted checkpoint BETWEEN the
    # two writes and back, and no maintained door does that (this
    # reconciler is the only head writer here and it moves exactly once onto
    # this checkpoint_id; the checkpointer's put() lives on the PG-only
    # saver surface the SQLite lane has not).
    priors = (
        db.query(SessionCheckpointReceipt)
        .filter(
            SessionCheckpointReceipt.session_id == session.id,
            SessionCheckpointReceipt.checkpoint_id == checkpoint_id,
            SessionCheckpointReceipt.write_digest == "",
        )
        .all()
    )
    if len(priors) > 1:
        raise TaskDecisionError(
            "policy_change_before_claim",
            "the ledger already records several wait-cursor receipts for this decision's checkpoint",
        )
    prior = priors[0] if priors else None
    if prior is not None and prior.checkpoint_digest != checkpoint_digest:
        raise TaskDecisionError(
            "policy_change_before_claim",
            "a wait-cursor checkpoint for this decision is already recorded with different content",
        )
    # D10: the session's accepted CHECKPOINT pointer stays reserved for real
    # ``GuardedPostgresSaver`` checkpoints, so it never names this synthetic
    # wait-cursor id. Replay is detected on the durable receipt instead: the
    # head already naming the recorded wait-cursor receipt is the landed swap.
    if prior is not None and session.accepted_head_id == prior.id:
        # The swap already landed: idempotent replay of a reconciled lane.
        return cursor
    if prior is not None and prior.parent_checkpoint_id != session.accepted_checkpoint_id:
        raise TaskDecisionError(
            "scope_mismatch",
            "the session head moved away from the parent this wait cursor was recorded under",
        )
    if prior is None:
        # P4, before the swap finalizes the origin: the wait cursor's
        # checkpoint receipt rides the maintained encoding - replayed
        # crashes find it already recorded instead of stacking a second one.
        receipt = SessionCheckpointReceipt(
            session_id=session.id,
            parent_checkpoint_id=session.accepted_checkpoint_id,
            checkpoint_id=checkpoint_id,
            write_digest="",
            checkpoint_digest=checkpoint_digest,
        )
        db.add(receipt)
        db.flush()
    else:
        receipt = prior
    # The cursor swap finalizes the origin's place: the session's accepted
    # head now names the successor's cursor; the origin row itself is not
    # touched - it stays terminal with its counters where they were.
    # The cursor swap finalizes the origin's place: the session's accepted
    # HEAD now names the successor's cursor. The accepted CHECKPOINT pointer is
    # left untouched (D10): it stays reserved for real ``GuardedPostgresSaver``
    # checkpoints, so ``get_tuple()``/``put()``/``restore.py`` never chase this
    # synthetic wait-cursor id into a missing saver row.
    session.accepted_head_id = receipt.id
    session.accepted_checkpoint_digest = checkpoint_digest
    session.updated_at = datetime.now(UTC)
    db.flush()
    # Parent §208 emission (spec D2, amendment 9ec1655): the REAL swap leg -
    # the receipt persisted and the head advanced moments above, inside this
    # same transaction and under the same live authority. The payloads are the
    # ONE shared projections of the post-swap state, so an emitted row and a
    # reload agree field-for-field. The replay-equal return far above (the
    # swap already landed) never reaches this leg: crash replays mint nothing
    # a second time, and every refusal path raised before any of this.
    append_schema2_event(
        db,
        conversation_id=session.conversation_id,
        run_id=successor.id,
        event_type="task.continued",
        envelope=TaskContinuedEvent(
            schema_version=2,
            task=project_task_summary_v2(db, task_id=task.id),
        ),
        actor_id=decision.actor_id or task.initiator_id,
    )
    append_schema2_event(
        db,
        conversation_id=session.conversation_id,
        run_id=successor.id,
        event_type="session.updated",
        envelope=SessionUpdatedEvent(
            schema_version=2,
            session=project_session_summary(db, session),
        ),
        actor_id=decision.actor_id or task.initiator_id,
    )
    return cursor


def reconcile_wait_to_end(
    db: Session,
    *,
    owner: SessionOwner,
    task_id: UUID,
    run_id: UUID | None = None,
) -> ExecutionCursor:
    """Settle a resolved stop/expiry wait to END - the old cursor only.

    P5's deterministic path, run BEFORE new input injects. The decision pair
    this disposition names is a SETTLED one: the task's request consumed by a
    stop (the maintained apply door cancels the task, mints no grant and
    records no successor) or an OPEN request past wall-clock expiry - which
    gets P6's durable ``state='expired'`` write under the same authority
    rule as 16C. A request still OPEN before its expiry REFUSES
    (``policy_change_before_claim``): reconciliation resolves nothing and the
    lane stays exactly where it waits - the refusal, not an auto-resolve, is
    Review Focus 4. A decision whose successor IS recorded COMPOSES with
    16C: the reconciler governs that pair and this disposition defers to it.

    What lands is one thing: the old cursor's deterministic END checkpoint -
    a ``task-wait-to-end:{task}`` ``SessionCheckpointReceipt`` riding the
    maintained encoding (empty ``write_digest``, payload digest in
    ``checkpoint_digest``, head naming it), recorded under the live session
    authority (a stale or forged token refuses with ``scope_mismatch`` and
    writes nothing) and moved onto before a parked wait's run settles
    FORWARD exactly once through its terminal word - ``cancelled`` for a
    stop, ``timed_out`` for an expiry - so the maintained entry admits the
    NEXT input while the old episode stays closed. The disposition grants no
    old-task authority (no grant row, no successor, no lineage row), runs no
    inference or tool work, and never reopens the origin: its attempt/fence/
    usage counters and the task's ledger (counters, active time, consumed,
    stamps) stay exactly where the wait left them - the long wait released
    capacity already (the Task 12 rule) and never charged active time. A
    crash before commit replays through the ledger: the recorded receipt
    governs, exactly one lands, the head moves once, and the settled
    cursor comes back identical.

    A multi-wait task legitimately records one historical schema-2 row per
    wait it opened, so ``run_id`` names the run whose wait this call
    reconciles: settled history on earlier runs/waits stays untouched and
    never hijacks this cursor, while an earlier wait still OPEN leaves the
    ledger ambiguous (``policy_change_before_claim``). Without ``run_id``
    the whole task-scoped ledger must name exactly one row - the shape the
    single-wait callers guarantee.
    """
    task = db.get(TaskRecord, task_id)
    if task is None or task.graph_version != 6:
        raise TaskDecisionError(
            "scope_mismatch", "only a durable v6 task can own a wait-to-END disposition"
        )
    rows = (
        db.query(TaskDecisionRecord)
        .filter_by(task_id=task_id)
        .filter(TaskDecisionRecord.schema_version == 2)
        .all()
    )
    if run_id is not None:
        # A multi-wait task records one historical schema-2 row per wait it
        # opened: only the row this run owns governs the wait-to-END cursor,
        # so settled history on earlier waits neither crashes nor hijacks.
        # An earlier wait still OPEN is genuinely unsettled - two open waits
        # cannot both govern the lane, so the ledger refuses.
        if any(row.run_id != run_id and row.state == "open" for row in rows):
            raise TaskDecisionError(
                "policy_change_before_claim",
                "an earlier wait on this task is still open: the ledger cannot name which wait ends the lane",
            )
        # One native conversation owns one extending run: a recorded
        # ``resuming_run_id`` that names the origin itself carries the wait back
        # onto that run, so it is no second lineage and governs nothing here.
        rows = [
            row
            for row in rows
            if row.run_id == run_id and row.resuming_run_id != row.run_id
        ]
    resumed = [row for row in rows if row.resuming_run_id is not None]
    if resumed:
        if len(resumed) > 1:
            raise TaskDecisionError(
                "policy_change_before_claim",
                "the ledger already records several successors for this task",
            )
        # Composition with 16C: a recorded successor's pair is reconciled by
        # the session-resume reconciler - the cursor swap it owns, restated
        # nowhere here.
        return reconcile_session_resume(db, owner=owner, decision_id=resumed[0].id)
    if len(rows) > 1:
        raise TaskDecisionError(
            "policy_change_before_claim",
            "the ledger already records several unresolved requests for this task",
        )
    decision = rows[0] if rows else None
    if decision is None:
        raise TaskDecisionError(
            "successor_missing",
            "no settled stop or expired request names this task's wait",
        )
    origin = db.get(Run, decision.run_id)
    if origin is None:
        raise TaskDecisionError(
            "successor_unbound", "the wait cursor's run is no longer recorded"
        )
    session = db.get(ConversationSession, origin.session_id) if origin.session_id is not None else None
    if session is None:
        raise TaskDecisionError(
            "successor_unbound", "the wait cursor carries no session identity"
        )
    # A parked wait released its owner through the parking door (``owner_run_id``
    # NULL, the claim already free): the reconciler accepts the injected token as
    # the newly claimed live authority, which must name the SAME persisted
    # session identity/epoch. The wait may already be settled when this call
    # lands: the maintained stop or expiry door moved the parked origin forward
    # to its own terminal word (``cancelled``/``timed_out``) before the delivery
    # hook reconciles the cursor, and that settled lane is the SAME wait - only
    # the END checkpoint lands, the origin and its counters stay untouched. A
    # NULL owner on any other lane - an origin that ended by another word
    # (``completed``/``failed``/``stale``) or one still running - carries no
    # live authority at all, so the 16C symmetry guard mirrored from
    # the session-resume reconciler refuses BEFORE any write. A still-owned lane
    # keeps the exact live-token rule.
    parked = session.owner_run_id is None
    if parked:
        if origin.status not in {
            "waiting_plan",
            "waiting_input",
            "waiting_config",
            "cancelled",
            "timed_out",
        }:
            raise TaskDecisionError(
                "scope_mismatch",
                "the session carries no live execution authority",
            )
        if owner.session_id != session.id or owner.epoch != session.epoch:
            raise TaskDecisionError(
                "scope_mismatch",
                "the injected owner does not name the parked session's identity and epoch",
            )
    else:
        live = SessionOwner(session.id, session.epoch, session.owner_run_id, session.owner_fence)
        if owner != live:
            raise TaskDecisionError(
                "scope_mismatch",
                "the injected owner is not the live session authority at its current fence",
            )

    now = datetime.now(UTC)
    if decision.state == "open":
        if _as_utc(decision.expires_at) >= now:
            raise TaskDecisionError(
                "policy_change_before_claim",
                "the task's request is still open: its own decision governs "
                "before any new task joins the lane",
            )
        decision.state = "expired"
        db.flush()
        terminal_word = "timed_out"
    elif decision.state == "expired":
        terminal_word = "timed_out"
    elif decision.state == CONSUMED_STATE and task.status == "cancelled":
        terminal_word = "cancelled"
    else:
        raise TaskDecisionError(
            "successor_missing",
            "nothing settled names this task's wait: the lane still waits for its next decision",
        )

    end_cursor = ExecutionCursor(
        run_id=origin.id,
        task_id=task.id,
        stage="finished",
        stage_key=None,
        decision_id=decision.id,
    )
    checkpoint_id = f"task-wait-to-end:{task_id}"
    checkpoint_digest = canonical_digest(end_cursor.model_dump(mode="json"))
    priors = (
        db.query(SessionCheckpointReceipt)
        .filter(
            SessionCheckpointReceipt.session_id == session.id,
            SessionCheckpointReceipt.checkpoint_id == checkpoint_id,
            SessionCheckpointReceipt.write_digest == "",
        )
        .all()
    )
    if len(priors) > 1:
        raise TaskDecisionError(
            "policy_change_before_claim",
            "the ledger already records several wait-to-END receipts for this checkpoint",
        )
    prior = priors[0] if priors else None
    if prior is not None and prior.checkpoint_digest != checkpoint_digest:
        raise TaskDecisionError(
            "policy_change_before_claim",
            "a wait-to-END checkpoint for this task is already recorded with different content",
        )
    if prior is not None and session.accepted_head_id == prior.id:
        # The wait-to-END swap already landed: idempotent replay of a settled lane.
        return end_cursor
    if prior is not None and prior.parent_checkpoint_id != session.accepted_checkpoint_id:
        raise TaskDecisionError(
            "scope_mismatch",
            "the session head moved away from the parent this wait cursor was recorded under",
        )
    if prior is None:
        receipt = SessionCheckpointReceipt(
            session_id=session.id,
            parent_checkpoint_id=session.accepted_checkpoint_id,
            checkpoint_id=checkpoint_id,
            write_digest="",
            checkpoint_digest=checkpoint_digest,
        )
        db.add(receipt)
        db.flush()
    else:
        receipt = prior
    session.accepted_head_id = receipt.id
    session.accepted_checkpoint_digest = checkpoint_digest
    session.updated_at = now
    if parked:
        # The parked wait released its owner (``owner_run_id`` NULL): settling the
        # wait to END hands the lane back to the entry for the next input, so the
        # session returns to the idle disposition (never blocked/archived).
        session.status = "idle"
    db.flush()
    # The cursor is settled: a PARKED wait's run now settles forward exactly
    # once through its terminal word (a terminal origin is already settled and
    # stays untouched with its counters). Only the waiting vocabulary moves;
    # a running or queued lane is not a settled wait and this disposition
    # names no wait for it.
    if origin.status in {"waiting_plan", "waiting_input", "waiting_config"}:
        origin.status = terminal_word
        origin.ended_at = now
        db.flush()
    return end_cursor
