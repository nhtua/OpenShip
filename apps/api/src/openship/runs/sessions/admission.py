"""Transactional admission and fenced ownership for conversation sessions."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from ...chat.models import Conversation, Message
from ...messaging.models import MessageTransportState
from ...messaging.outbox import enqueue_run
from ...workspace.lifecycle import ArchiveStateError, assert_active_conversation
from ...workspace.models import Project
from ..inbox.models import ConversationInboxEntry
from ..models import ACTIVE_RUN_STATUSES, Run, RunJob
from ..queue import Claim
from .models import ConversationSession, SessionEntry
from .ownership import SessionOwner


class SessionAdmissionError(RuntimeError):
    """Admission or ownership changed before its transaction could commit."""


#: Coded reason the rollout gate read raises while planning v2 is disabled.
#: The name mirrors the maintained gate semantics: ``execution/admission.py``
#: refuses v6 tool admission with ``planning_v2_disabled`` and ``dispatch.py``
#: refuses to resolve a graph-6 chat run. The gate VALUE is only ever READ
#: here - ``config.py`` keeps ``planning_v2_enabled = False`` in source, and a
#: test may only ever enable it in memory (18-D1, P6).
ROLLOUT_GATE_OFF_REASON = "planning v2 rollout gate is off: planning_v2_disabled"
#: Coded reason for a session the restore audit suspended (18-C's
#: ``blocked`` disposition word). It keeps the refusal honest: the maintained
#: scope/archived door below still reports its own reason for every other
#: disposition word, so a blocked session never borrows the "foreign or
#: archived" attribution for a decision its restore audit, not scope, made.
RESTORE_BLOCKED_REASON = "session restore audit suspended execution"


def _require_planning_v2_rollout() -> None:
    """GATE READ: refuse v6 session admission while the rollout gate is off.

    The gate value is read, never written (18-D1). While it is off, a v6
    lineage cannot be opened through the rollout door even by direct call, and
    nothing is written before the refusal, so a rollback keeps the durable v6
    rows exactly as they were.
    """
    from ...config import settings

    if not settings.planning_v2_enabled:
        raise SessionAdmissionError(ROLLOUT_GATE_OFF_REASON)


def _admitted_v6_loop_limits(effective, resolved, *, deadline_seconds):
    """Intersect effective task ceilings with truthful resolved snapshot caps."""
    from ...capabilities.contracts import LoopLimits

    return LoopLimits(
        deadline_seconds=min(deadline_seconds, resolved.deadline_seconds),
        max_tool_calls=min(effective.max_tool_calls, resolved.max_tool_calls),
        max_model_turns=min(effective.max_model_turns, resolved.max_model_turns),
        max_generation_attempts=min(
            effective.max_generation_attempts, resolved.max_generation_attempts
        ),
        max_output_tokens_per_request=min(
            effective.max_output_tokens_per_request,
            resolved.max_output_tokens_per_request,
        ),
        max_total_output_tokens=min(
            effective.max_total_output_tokens, resolved.max_total_output_tokens
        ),
    )


def _locked_scope(
    db: Session, *, user_id: UUID, conversation_id: UUID
) -> tuple[Conversation, Project]:
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    project = (
        db.query(Project)
        .filter(Project.id == conversation.project_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if project is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        assert_active_conversation(conversation, project)
    except ArchiveStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return conversation, project


def _session_for_update(
    db: Session, *, conversation_id: UUID
) -> ConversationSession | None:
    # Discover the ID without a row lock. Mutation follows conversation/project
    # locks and revalidates the row under FOR UPDATE.
    identity = (
        db.query(ConversationSession.id)
        .filter(
            ConversationSession.conversation_id == conversation_id,
            ConversationSession.status != "archived",
        )
        .order_by(ConversationSession.epoch.desc())
        .first()
    )
    if identity is None:
        return None
    return (
        db.query(ConversationSession)
        .filter(
            ConversationSession.id == identity[0],
            ConversationSession.conversation_id == conversation_id,
            ConversationSession.status != "archived",
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )


def _claim_rows(
    db: Session, *, claim: Claim, require_owner: bool
) -> tuple[ConversationSession, Run, RunJob]:
    identity = (
        db.query(Run.conversation_id, Run.project_id, Run.session_id)
        .filter(Run.id == claim.run_id)
        .one_or_none()
    )
    if identity is None or identity.session_id is None:
        raise SessionAdmissionError("claim is not bound to a conversation session")
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == identity.conversation_id,
            Conversation.project_id == identity.project_id,
            Conversation.archived_at.is_(None),
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if conversation is None:
        raise SessionAdmissionError("conversation is archived or unavailable")
    project = (
        db.query(Project)
        .filter(Project.id == identity.project_id, Project.archived_at.is_(None))
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if project is None:
        raise SessionAdmissionError("project is archived or unavailable")
    session = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.id == identity.session_id,
            ConversationSession.conversation_id == conversation.id,
            ConversationSession.project_id == project.id,
            ConversationSession.graph_version == 6,
            ConversationSession.status == "active",
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if session is None:
        raise SessionAdmissionError("session is unavailable")
    run = (
        db.query(Run)
        .filter(
            Run.id == claim.run_id,
            Run.kind == "chat",
            Run.session_id == session.id,
            Run.conversation_id == conversation.id,
            Run.project_id == project.id,
            Run.graph_version == 6,
            Run.status == "running",
            Run.fence == claim.fence,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if run is None:
        raise SessionAdmissionError("claim is stale or run is not executable")
    lease_clock = (
        func.clock_timestamp()
        if db.get_bind().dialect.name == "postgresql"
        else datetime.now(UTC)
    )
    job = (
        db.query(RunJob)
        .filter(
            RunJob.run_id == run.id,
            RunJob.fence == claim.fence,
            RunJob.owner_id == claim.worker_id,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if job is None:
        raise SessionAdmissionError("claim ownership changed")
    lease_is_live = (
        db.query(RunJob.lease_until > lease_clock).filter(RunJob.id == job.id).scalar()
    )
    if not lease_is_live:
        raise SessionAdmissionError("claim lease is expired")
    if require_owner and (
        session.owner_run_id != run.id or session.owner_fence != claim.fence
    ):
        raise SessionAdmissionError("claim no longer owns the session")
    return session, run, job


def lock_session_claim(
    db: Session, *, claim: Claim
) -> tuple[ConversationSession, Run, RunJob]:
    """Lock the current graph-6 session claim in canonical scope-to-job order."""
    return _claim_rows(db, claim=claim, require_owner=True)


def admit_session_input(
    db: Session,
    *,
    user_id: UUID,
    conversation_id: UUID,
    message_id: UUID,
    through_sequence: int,
) -> Run:
    """Create a queued v6 run and bind its input frontier in the caller transaction."""
    if through_sequence < 1:
        raise SessionAdmissionError("input frontier must be positive")
    conversation, project = _locked_scope(
        db, user_id=user_id, conversation_id=conversation_id
    )
    message = (
        db.query(Message)
        .filter(
            Message.id == message_id,
            Message.conversation_id == conversation.id,
        )
        .with_for_update()
        .one_or_none()
    )
    if message is None or message.role != "user":
        raise SessionAdmissionError("input message is outside the conversation")
    session = _session_for_update(db, conversation_id=conversation.id)
    existing_entry = (
        db.query(SessionEntry)
        .filter(
            SessionEntry.session_id == session.id,
            SessionEntry.stable_id == f"input:{message_id}",
        )
        .first()
        if session is not None
        else None
    )
    if (
        session is not None
        and existing_entry is not None
        and message.run_id is not None
    ):
        existing_run = db.get(Run, message.run_id)
        if existing_run is not None and existing_run.session_id == session.id:
            return existing_run
    if message.run_id is not None:
        raise SessionAdmissionError("input message is already bound to a run")

    active_legacy = (
        db.query(Run.id)
        .filter(
            Run.conversation_id == conversation.id,
            Run.graph_version != 6,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .first()
    )
    if active_legacy is not None:
        raise SessionAdmissionError("legacy execution boundary is active")
    if session is None:
        # The conversation lock serializes normal bootstrap. Recheck both
        # predicates explicitly so a missed/foreign session or orphan v6 run
        # cannot be papered over by creating a second lineage.
        non_archived_session = (
            db.query(ConversationSession.id)
            .filter(
                ConversationSession.conversation_id == conversation.id,
                ConversationSession.status != "archived",
            )
            .first()
        )
        if non_archived_session is not None:
            raise SessionAdmissionError(
                "a non-archived session appeared during bootstrap"
            )
        active_v6 = (
            db.query(Run.id)
            .filter(
                Run.conversation_id == conversation.id,
                Run.graph_version == 6,
                Run.status.in_(ACTIVE_RUN_STATUSES),
            )
            .first()
        )
        if active_v6 is not None:
            raise SessionAdmissionError("an active v6 run has no eligible session")
        epoch = (
            db.query(func.max(ConversationSession.epoch))
            .filter(ConversationSession.conversation_id == conversation.id)
            .scalar()
            or 0
        ) + 1
        session = ConversationSession(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            project_id=project.id,
            epoch=epoch,
            graph_version=6,
            state_version=1,
            status="active",
            input_frontier=0,
        )
        db.add(session)
        db.flush()
    if session.status == "blocked":
        # A session the restore audit suspended (18-C) is refused for the
        # reason the audit recorded, not the scope attribution below, which
        # stays the maintained door for every other disposition word.
        raise SessionAdmissionError(RESTORE_BLOCKED_REASON)
    if session.project_id != project.id or session.status not in {"active", "idle"}:
        raise SessionAdmissionError("session scope is foreign or archived")
    active_session_run = (
        db.query(Run.id)
        .filter(
            Run.session_id == session.id,
            Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .first()
    )
    if active_session_run is not None:
        raise SessionAdmissionError("session already has an admitted execution")
    if session.owner_run_id is not None:
        owner_run = db.get(Run, session.owner_run_id)
        if owner_run is not None and owner_run.status in ACTIVE_RUN_STATUSES:
            raise SessionAdmissionError("session writer is busy; input remains queued")
    if through_sequence <= session.input_frontier:
        raise SessionAdmissionError("input frontier is stale")

    inbox_entry = (
        db.query(ConversationInboxEntry)
        .filter(
            ConversationInboxEntry.conversation_id == conversation.id,
            ConversationInboxEntry.message_id == message.id,
        )
        .with_for_update()
        .one_or_none()
    )
    if inbox_entry is not None:
        older = (
            db.query(ConversationInboxEntry.id)
            .filter(
                ConversationInboxEntry.conversation_id == conversation.id,
                ConversationInboxEntry.sequence < inbox_entry.sequence,
                ConversationInboxEntry.status.in_(("awaiting", "queued")),
            )
            .first()
        )
        if older is not None:
            raise SessionAdmissionError("an earlier inbox input is still pending")
        if inbox_entry.sequence != through_sequence:
            raise SessionAdmissionError("input frontier does not match inbox sequence")

    run = Run(
        id=uuid.uuid4(),
        conversation_id=conversation.id,
        project_id=project.id,
        session_id=session.id,
        graph_thread_id=str(session.id),
        client_request_id=inbox_entry.client_request_id if inbox_entry else None,
        status="queued",
        attempt=0,
        fence=0,
        kind="chat",
        graph_version=6,
        model_selection="{}",
        model_configuration="{}",
        execution_configuration="{}",
    )
    # V6 must pin the same server-resolved model and capability authority that
    # the worker will consume. The inbox request contains only the user's
    # profile selection; capability references are rebuilt from current policy.
    request_data = json.loads(inbox_entry.request_json) if inbox_entry else {}
    from ...capabilities.catalog import load_aws_read_catalog
    from ...capabilities.contracts import ExecutionLimits, LoopLimits
    from ...config import settings
    from ...sandboxes.profile_schema import catalog_digest
    from ...sandboxes.profiles import runtime_catalog
    from ..service import (
        _owned_artifact_refs,
        _resolve_task_selection,
        _tool_chat_execution,
    )
    from ..tasks.contracts import TaskContext, TaskLimits
    from ..tasks.v6_contracts import ConversationEpisodeLimits, ExecutionConfigV6

    model_config = _resolve_task_selection(
        request_data.get("provider_profile_id"),
        request_data.get("fallback_profile_ids"),
    )
    v5_context = TaskContext(
        root_run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user_id,
        scope="conversation",
        mode=request_data.get("agent_mode") or "auto",
        graph_version=5,
        original_intent=message.content,
    )
    execution_v5 = None
    policy_revision = None
    if request_data.get("enable_tools"):
        artifact_refs = _owned_artifact_refs(
            db, conversation, request_data.get("artifact_ids") or ()
        )
        execution_v5, policy_revision = _tool_chat_execution(
            db,
            project.id,
            model_config,
            artifact_refs,
            request_data.get("connector_selections") or {},
            task_context=v5_context,
        )
    catalog = runtime_catalog()
    from ..tasks.clock import effective_loop_limits

    task_limits = (
        effective_loop_limits(
            execution_v5,
            profile_limits=model_config.limits,
        )
        if execution_v5 is not None
        else TaskLimits()
    )
    resolved_deadline = min(
        settings.workflow_run_timeout_seconds,
        int(model_config.limits.run_timeout_seconds),
    )
    effective_loop = LoopLimits(
        deadline_seconds=resolved_deadline,
        max_tool_calls=task_limits.max_tool_calls,
        max_model_turns=task_limits.max_model_turns,
        max_generation_attempts=task_limits.max_generation_attempts,
        max_output_tokens_per_request=task_limits.max_output_tokens_per_request,
        max_total_output_tokens=task_limits.max_total_output_tokens,
    )
    resolved_loop_limits = (
        execution_v5.loop_limits if execution_v5 is not None else effective_loop
    )
    v6_loop_limits = _admitted_v6_loop_limits(
        task_limits, resolved_loop_limits, deadline_seconds=resolved_deadline
    )
    if v6_loop_limits.max_tool_calls == 0:
        raise SessionAdmissionError(
            "v6 admission cannot represent a task with zero tool calls"
        )
    execution = ExecutionConfigV6(
        session_id=session.id,
        session_epoch=session.epoch,
        input_frontier=through_sequence,
        allowed_capabilities=execution_v5.allowed_capabilities if execution_v5 else (),
        selected_artifacts=execution_v5.selected_artifacts if execution_v5 else (),
        connector_refs=execution_v5.connector_refs if execution_v5 else (),
        credential_binding_refs=execution_v5.credential_binding_refs
        if execution_v5
        else (),
        admitted_context_message_ids=(),
        conversation_artifacts=execution_v5.conversation_artifacts
        if execution_v5
        else (),
        preferred_search_kind=execution_v5.preferred_search_kind
        if execution_v5
        else None,
        aws_read_catalog_digest=load_aws_read_catalog().digest,
        limits=execution_v5.limits if execution_v5 else ExecutionLimits(),
        loop_limits=v6_loop_limits,
        task_context=v5_context.model_copy(update={"graph_version": 6}),
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=ConversationEpisodeLimits(
            max_plan_steps=task_limits.max_steps,
            max_tool_calls=task_limits.max_tool_calls,
            max_model_turns=task_limits.max_model_turns,
            max_generation_attempts=task_limits.max_generation_attempts,
            max_output_tokens=task_limits.max_total_output_tokens,
        ),
    )
    run.model_selection = json.dumps(
        {
            "profile_id": model_config.primary.id,
            "fallback_profile_ids": [item.id for item in model_config.fallbacks],
        },
        sort_keys=True,
    )
    run.model_configuration = model_config.model_dump_json()
    run.execution_configuration = execution.model_dump_json()
    run.tool_policy_revision = policy_revision
    db.add(run)
    db.flush()
    message.run_id = run.id
    session.input_frontier = through_sequence
    session.status = "active"
    session.updated_at = datetime.now(UTC)
    last_sequence = (
        db.query(func.max(SessionEntry.sequence))
        .filter(SessionEntry.session_id == session.id)
        .scalar()
    )
    entry = SessionEntry(
        session_id=session.id,
        stable_id=f"input:{message.id}",
        sequence=(last_sequence + 1 if last_sequence is not None else 0),
        provenance="message",
        reference_type="message",
        reference_id=str(message.id),
    )
    db.add(entry)
    if inbox_entry is not None:
        inbox_entry.run_id = run.id
        inbox_entry.disposition = "queued"
        inbox_entry.status = "promoted"
    job = RunJob(run_id=run.id, fence=0)
    db.add(job)
    db.flush()
    transport = db.query(MessageTransportState).filter_by(id=1).one()
    enqueue_run(db, run.id, job.dispatch_generation, epoch=transport.transport_epoch)
    return run


def admit_v6_session_input(
    db: Session,
    *,
    user_id: UUID,
    conversation_id: UUID,
    message_id: UUID,
    through_sequence: int,
) -> Run:
    """Rollout-gated entry to v6 session admission (18-D1, P6).

    The rollout gate is READ here and decides: with ``planning_v2_enabled``
    off - the source value - v6 admission refuses with its own coded reason
    BEFORE any row is touched, so a gate-off rollback leaves the durable v6
    data intact and blocked. With the gate enabled the maintained admission
    door runs unchanged, so a rolled-out deployment admits through the same
    transaction, frontiers and fences as before.
    """
    _require_planning_v2_rollout()
    return admit_session_input(
        db,
        user_id=user_id,
        conversation_id=conversation_id,
        message_id=message_id,
        through_sequence=through_sequence,
    )


def acquire_session_owner(db: Session, *, claim: Claim) -> SessionOwner:
    """Transfer the session writer to this live, current-fence queue claim."""
    session, run, _ = _claim_rows(db, claim=claim, require_owner=False)
    if session.owner_run_id is not None:
        if session.owner_run_id == run.id and session.owner_fence == claim.fence:
            return SessionOwner(session.id, session.epoch, run.id, claim.fence)
        previous = (
            db.get(Run, session.owner_run_id)
            if session.owner_run_id != run.id
            else None
        )
        if previous is not None and previous.status in ACTIVE_RUN_STATUSES:
            raise SessionAdmissionError("session already has a live execution owner")
    session.owner_run_id = run.id
    session.owner_fence = claim.fence
    session.status = "active"
    session.updated_at = datetime.now(UTC)
    db.flush()
    return SessionOwner(session.id, session.epoch, run.id, claim.fence)


def release_session_owner(
    db: Session, *, owner: SessionOwner, disposition: str
) -> None:
    """Release a live owner and persist the session's durable disposition."""
    if disposition not in {"active", "idle", "waiting", "blocked", "archived"}:
        raise ValueError("unsupported session disposition")
    identity = (
        db.query(
            ConversationSession.conversation_id,
            ConversationSession.project_id,
        )
        .filter(ConversationSession.id == owner.session_id)
        .one_or_none()
    )
    if identity is None:
        raise SessionAdmissionError("session owner token is stale")
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == identity.conversation_id,
            Conversation.project_id == identity.project_id,
        )
        .with_for_update()
        .one_or_none()
    )
    project = (
        db.query(Project)
        .filter(Project.id == identity.project_id)
        .with_for_update()
        .one_or_none()
    )
    if conversation is None or project is None:
        raise SessionAdmissionError("session owner scope is unavailable")
    session = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.id == owner.session_id,
            ConversationSession.epoch == owner.epoch,
            ConversationSession.conversation_id == conversation.id,
            ConversationSession.project_id == project.id,
            ConversationSession.owner_run_id == owner.run_id,
            ConversationSession.owner_fence == owner.fence,
        )
        .with_for_update()
        .one_or_none()
    )
    if session is None:
        raise SessionAdmissionError("session owner token is stale")
    run = (
        db.query(Run)
        .filter(
            Run.id == owner.run_id,
            Run.session_id == session.id,
            Run.conversation_id == conversation.id,
            Run.project_id == project.id,
            Run.graph_version == 6,
            Run.fence == owner.fence,
        )
        .with_for_update()
        .one_or_none()
    )
    if run is None:
        raise SessionAdmissionError("session owner token is stale")
    db.query(RunJob).filter(
        RunJob.run_id == owner.run_id,
        RunJob.fence == owner.fence,
    ).with_for_update().one_or_none()
    session.owner_run_id = None
    session.owner_fence = None
    session.status = disposition
    session.updated_at = datetime.now(UTC)
    db.flush()


def import_manual_outcome(
    db: Session, *, session_id: UUID, claim: Claim, outcome_id: UUID
) -> SessionEntry:
    """Import one committed tool message into the owned session by stable identity."""
    session, run, _ = _claim_rows(db, claim=claim, require_owner=True)
    if session.id != session_id:
        raise SessionAdmissionError("manual outcome belongs to another session")
    message = (
        db.query(Message)
        .filter(
            Message.id == outcome_id,
            Message.conversation_id == session.conversation_id,
            Message.run_id == run.id,
            Message.role == "tool",
        )
        .one_or_none()
    )
    if message is None:
        raise SessionAdmissionError("manual outcome is not committed under this run")
    stable_id = f"manual-outcome:{outcome_id}"
    existing = (
        db.query(SessionEntry)
        .filter(
            SessionEntry.session_id == session.id,
            SessionEntry.stable_id == stable_id,
        )
        .one_or_none()
    )
    if existing is not None:
        return existing
    last = (
        db.query(func.max(SessionEntry.sequence))
        .filter(SessionEntry.session_id == session.id)
        .scalar()
    )
    entry = SessionEntry(
        session_id=session.id,
        stable_id=stable_id,
        sequence=(last + 1 if last is not None else 0),
        provenance="operation",
        reference_type="message",
        reference_id=str(message.id),
    )
    db.add(entry)
    db.flush()
    return entry
