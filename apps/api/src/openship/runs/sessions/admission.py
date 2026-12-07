"""Transactional admission and fenced ownership for conversation sessions."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from ...artifacts.models import Artifact
from ...chat.models import Conversation, Message
from ...execution.models import ToolOperation
from ...messaging.models import MessageTransportState
from ...messaging.outbox import enqueue_run
from ...workspace.lifecycle import ArchiveStateError, assert_active_conversation
from ...workspace.models import Project
from ..inbox.models import ConversationInboxEntry
from ..models import ACTIVE_RUN_STATUSES, Run, RunJob
from ..queue import Claim
from .eligibility import RUNTIME_GENERATION, STATE_VERSION
from .models import ConversationSession, SessionEntry
from .ownership import SessionOwner


class SessionAdmissionError(RuntimeError):
    """Admission or ownership changed before its transaction could commit."""


#: Coded reason for a session the restore audit suspended (18-C's
#: ``blocked`` disposition word). It keeps the refusal honest: the maintained
#: scope/archived door below still reports its own reason for every other
#: disposition word, so a blocked session never borrows the "foreign or
#: archived" attribution for a decision its restore audit, not scope, made.
#: The rollout gate itself stays OUTSIDE this module (18-D review, N1):
#: ``runs/inbox/promotion.py`` already gates before admission, and the
#: maintained v6 entry points (``execution/admission.py``, ``runs/tasks/inputs.py``,
#: ``sandboxes/tool.py``, ``dispatch.py``) refuse end-to-end while the source
#: gate is off, so a gate READ of our own here would be unwired surface.
RESTORE_BLOCKED_REASON = "session restore audit suspended execution"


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
    identity = (
        db.query(Conversation.project_id)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
        )
        .one_or_none()
    )
    if identity is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    project = (
        db.query(Project)
        .filter(Project.id == identity.project_id)
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if project is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == conversation_id,
            Conversation.user_id == user_id,
            Conversation.project_id == project.id,
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if conversation is None:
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
    project = (
        db.query(Project)
        .filter(Project.id == identity.project_id, Project.archived_at.is_(None))
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if project is None:
        raise SessionAdmissionError("project is archived or unavailable")
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == identity.conversation_id,
            Conversation.project_id == project.id,
            Conversation.archived_at.is_(None),
        )
        .with_for_update()
        .populate_existing()
        .one_or_none()
    )
    if conversation is None:
        raise SessionAdmissionError("conversation is archived or unavailable")
    session = (
        db.query(ConversationSession)
        .filter(
            ConversationSession.id == identity.session_id,
            ConversationSession.conversation_id == conversation.id,
            ConversationSession.project_id == project.id,
            ConversationSession.graph_version == 6,
            ConversationSession.status.in_(
                ("active",) if require_owner else ("active", "idle")
            ),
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
    if conversation.agent_runtime != RUNTIME_GENERATION:
        # An older conversation is outside this runtime: the door refuses before
        # it can create a session, a run or a command, and writes nothing.
        raise SessionAdmissionError("conversation runtime generation unavailable")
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
            state_version=STATE_VERSION,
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

    # One native conversation extends ONE run: a settled v6 chat run of this
    # session is the conversation's own lineage and is re-queued in place below
    # (only a fresh conversation mints the first one).
    extending = (
        db.query(Run)
        .filter(
            Run.session_id == session.id,
            Run.kind == "chat",
            Run.graph_version == 6,
            ~Run.status.in_(ACTIVE_RUN_STATUSES),
        )
        .order_by(Run.updated_at.desc())
        .with_for_update()
        .populate_existing()
        .first()
    )
    if extending is None:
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
    else:
        run = extending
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
        _build_capability_configs,
        _chat_tool_authority,
        _owned_artifact_refs,
        _resolve_task_selection,
    )
    from ..tasks.contracts import ConversationArtifact, TaskContext, TaskLimits
    from ..tasks.v6_contracts import ConversationEpisodeLimits, ExecutionConfigV6

    model_config = _resolve_task_selection(
        request_data.get("provider_profile_id"),
        request_data.get("fallback_profile_ids"),
    )
    task_context = TaskContext(
        root_run_id=run.id,
        project_id=project.id,
        conversation_id=conversation.id,
        initiator_id=user_id,
        scope="conversation",
        mode=request_data.get("agent_mode") or "auto",
        graph_version=6,
        original_intent=message.content,
    )
    allowed_capabilities = ()
    selected_artifacts = ()
    connector_refs = ()
    credential_binding_refs = ()
    preferred_search_kind = None
    policy_revision = None
    declared_ceilings = TaskLimits()
    resolved_loop_limits = None
    if request_data.get("enable_tools"):
        # The authority the episode may use resolves through the same door the
        # manual writer branch uses; the snapshot itself is pinned as v6 below.
        artifact_refs = _owned_artifact_refs(
            db, conversation, request_data.get("artifact_ids") or ()
        )
        (
            allowed_capabilities,
            connector_refs,
            credential_binding_refs,
            preferred_search_kind,
            policy_revision,
            declared_ceilings,
            resolved_loop_limits,
        ) = _chat_tool_authority(
            db,
            project.id,
            model_config,
            request_data.get("connector_selections") or {},
        )
        selected_artifacts = artifact_refs
    catalog = runtime_catalog()
    from ..tasks.clock import task_ceilings

    pinned_episode = request_data.get("scenario") == "pinned-episode"
    pinned_deadline = None
    if pinned_episode:
        # R10: a pinned-episode turn admits its exact ceilings in the pre-claim
        # snapshot itself. EVERY proposed pinned ceiling - steps, tool calls,
        # model turns, generation attempts, per-request and total output, and
        # the run deadline - is checked here BEFORE any ceiling is written,
        # against every authority that bounds it: the contract ceiling (the
        # :class:`TaskLimits` defaults double as its upper bounds), the
        # operator's deployment settings where they name a bound, and the
        # resolved profile snapshot where it does. A proposed cap above any
        # authority that bounds it is refused, never silently lowered; the
        # maintained lowering door below still narrows, but only ceilings
        # this check already admitted. No Run is widened, no authority
        # function is replaced.
        pinned_steps = 8
        pinned_tool_calls = 16
        pinned_turns = 16
        pinned_attempts = 16
        pinned_output = 4_000
        pinned_total_output = 48_000
        pinned_deadline = 1_800
        profile_limits = model_config.limits
        contract_ceiling = TaskLimits()
        # (proposed, contract ceiling, operator ceiling, profile ceiling) -
        # a ``None`` bound means that authority names no ceiling for the
        # dimension, so it cannot refuse this proposal.
        if any(
            proposed > bound
            for _name, proposed, contract_bound, operator_bound, profile_bound in (
                ("steps", pinned_steps, contract_ceiling.max_steps, None, None),
                ("tool_calls", pinned_tool_calls, contract_ceiling.max_tool_calls, None, None),
                ("model_turns", pinned_turns, contract_ceiling.max_model_turns, None, None),
                (
                    # The maintained lowering door below narrows attempts
                    # against the resolved profile too
                    # (:func:`task_ceilings` caps by
                    # ``profile_limits.max_attempts``), so the profile IS an
                    # attempts authority here: a profile that cannot admit the
                    # pinned ceiling is refused, never quietly lowered.
                    "generation_attempts",
                    pinned_attempts,
                    contract_ceiling.max_generation_attempts,
                    settings.agentic_max_generation_attempts,
                    int(profile_limits.max_attempts),
                ),
                (
                    "output_per_request",
                    pinned_output,
                    contract_ceiling.max_output_tokens_per_request,
                    settings.model_max_tokens,
                    profile_limits.max_output_tokens,
                ),
                (
                    # The profile's total-token budget covers inputs too, so
                    # it is not an OUTPUT ceiling authority; the contract
                    # bound is, and the maintained lowering door below still
                    # narrows against the profile where it applies.
                    "total_output",
                    pinned_total_output,
                    contract_ceiling.max_total_output_tokens,
                    None,
                    None,
                ),
                (
                    "deadline_seconds",
                    pinned_deadline,
                    None,
                    int(settings.workflow_run_timeout_seconds),
                    int(profile_limits.run_timeout_seconds),
                ),
            )
            for bound in (contract_bound, operator_bound, profile_bound)
            if bound is not None
        ):
            raise SessionAdmissionError(
                "pinned-episode ceilings exceed the admitted profile or operator limits"
            )
        declared_ceilings = TaskLimits(
            max_steps=pinned_steps,
            max_tool_calls=pinned_tool_calls,
            max_model_turns=pinned_turns,
            max_generation_attempts=pinned_attempts,
            max_output_tokens_per_request=pinned_output,
            max_total_output_tokens=pinned_total_output,
        )
    ceilings = (
        task_ceilings(declared_ceilings, profile_limits=model_config.limits)
        if request_data.get("enable_tools")
        else TaskLimits()
    )
    resolved_deadline = (
        pinned_deadline
        if pinned_deadline is not None
        else min(
            settings.workflow_run_timeout_seconds,
            int(model_config.limits.run_timeout_seconds),
        )
    )
    if resolved_loop_limits is None:
        # An episode without tools still charges against one declared ceiling
        # set, never against generic LoopLimits defaults.
        resolved_loop_limits = LoopLimits(
            deadline_seconds=resolved_deadline,
            max_tool_calls=ceilings.max_tool_calls,
            max_model_turns=ceilings.max_model_turns,
            max_generation_attempts=ceilings.max_generation_attempts,
            max_output_tokens_per_request=ceilings.max_output_tokens_per_request,
            max_total_output_tokens=ceilings.max_total_output_tokens,
        )
    v6_loop_limits = _admitted_v6_loop_limits(
        ceilings, resolved_loop_limits, deadline_seconds=resolved_deadline
    )
    if v6_loop_limits.max_tool_calls == 0:
        raise SessionAdmissionError(
            "v6 admission cannot represent a task with zero tool calls"
        )
    conversation_artifact_rows = (
        db.query(Artifact)
        .filter(
            Artifact.conversation_id == conversation.id,
            Artifact.project_id == project.id,
            Artifact.status == "ready",
            Artifact.mutability == "immutable",
        )
        .order_by(Artifact.created_at.desc())
        .all()
    )
    selected_ids = {ref.id for ref in selected_artifacts}
    conversation_artifacts = tuple(
        ConversationArtifact(
            id=row.id,
            name=row.display_name or "",
            media_type=row.media_type or "application/octet-stream",
            size_bytes=row.size_bytes,
            sha256=row.sha256,
        )
        for row in conversation_artifact_rows
        if row.id not in selected_ids
    )
    last_sequence = (
        db.query(func.max(SessionEntry.sequence))
        .filter(SessionEntry.session_id == session.id)
        .scalar()
    )
    entry_sequence = last_sequence + 1 if last_sequence is not None else 0
    aws_digest = load_aws_read_catalog().digest
    execution = ExecutionConfigV6(
        runtime_generation=RUNTIME_GENERATION,
        session_id=session.id,
        session_epoch=session.epoch,
        input_frontier=entry_sequence,
        allowed_capabilities=allowed_capabilities,
        selected_artifacts=selected_artifacts,
        connector_refs=connector_refs,
        credential_binding_refs=credential_binding_refs,
        admitted_context_message_ids=(),
        conversation_artifacts=conversation_artifacts,
        preferred_search_kind=preferred_search_kind,
        aws_read_catalog_digest=aws_digest,
        capability_configs=_build_capability_configs(
            allowed_capabilities,
            connector_refs=connector_refs,
            preferred_search_kind=preferred_search_kind,
            aws_read_catalog_digest=aws_digest,
        ),
        limits=ExecutionLimits(),
        loop_limits=v6_loop_limits,
        task_context=task_context,
        profile_catalog=catalog,
        profile_catalog_digest=catalog_digest(catalog),
        episode_limits=(
            ConversationEpisodeLimits(
                max_plan_steps=pinned_steps,
                max_tool_calls=pinned_tool_calls,
                max_model_turns=pinned_turns,
                max_generation_attempts=pinned_attempts,
                max_output_tokens=pinned_total_output,
            )
            if pinned_episode
            else ConversationEpisodeLimits(
                max_plan_steps=ceilings.max_steps,
                max_tool_calls=ceilings.max_tool_calls,
                max_model_turns=ceilings.max_model_turns,
                max_generation_attempts=ceilings.max_generation_attempts,
                max_output_tokens=ceilings.max_total_output_tokens,
            )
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
    if extending is not None:
        # The settled lineage re-enters: its terminal bookkeeping is cleared so
        # the new turn owns a fresh execution window, and its per-turn ceilings
        # charge the claim fence the new generation gets.
        run.status = "queued"
        run.attempt = 0
        run.ended_at = None
        run.error_code = None
        run.provider_started_at = None
        run.execution_started_at = None
        run.execution_deadline_at = None
        run.updated_at = datetime.now(UTC)
    if extending is None:
        db.add(run)
    db.flush()
    if selected_artifacts:
        # The immutable input receipt: an upload this turn admits becomes this
        # run's input, so the run is its producer. The maintained task-input
        # authority then resolves the step's binding to this run without a
        # separate producer operation, and the staged bytes stay the upload's
        # own - the same identity the verifier reads back.
        for ref in selected_artifacts:
            row = db.get(Artifact, ref.id)
            if row is not None and row.originating_run_id is None:
                row.originating_run_id = run.id
    message.run_id = run.id
    session.input_frontier = through_sequence
    session.status = "active"
    session.updated_at = datetime.now(UTC)
    entry = SessionEntry(
        session_id=session.id,
        stable_id=f"input:{message.id}",
        sequence=entry_sequence,
        provenance="message",
        reference_type="message",
        reference_id=str(message.id),
    )
    db.add(entry)
    if inbox_entry is not None:
        inbox_entry.run_id = run.id
        inbox_entry.disposition = "queued"
        inbox_entry.status = "promoted"
    if extending is not None:
        # The next turn of the SAME lineage: the lease its last generation held
        # is released and the job moves to a fresh dispatch generation, which is
        # the identity the outbox command intent is keyed by.
        job = (
            db.query(RunJob)
            .filter_by(run_id=run.id)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        if job is None:
            job = RunJob(run_id=run.id, fence=run.fence, dispatch_generation=1)
            db.add(job)
        else:
            job.owner_id = None
            job.lease_until = None
            job.available_at = datetime.now(UTC)
            job.dispatch_generation += 1
    else:
        job = RunJob(run_id=run.id, fence=0)
        db.add(job)
    db.flush()
    transport = db.query(MessageTransportState).filter_by(id=1).one()
    enqueue_run(db, run.id, job.dispatch_generation, epoch=transport.transport_epoch)
    return run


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
    project = (
        db.query(Project)
        .filter(Project.id == identity.project_id)
        .with_for_update()
        .one_or_none()
    )
    conversation = (
        db.query(Conversation)
        .filter(
            Conversation.id == identity.conversation_id,
            Conversation.project_id == identity.project_id,
        )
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
    """Import one committed manual tool outcome into the owned session by stable identity.

    The outcome a maintained manual door really commits is the operation its
    tool run published - the v6-native runtime never writes a tool ``Message``
    row - so the door names that run and resolves its committed operations
    inside the session's conversation. Multi-operation outcomes (a manual
    ``sandbox_analysis`` that ran several operations) serialize one entry per
    operation, the first under the outcome's own stable identity and each
    later one qualified by the operation's; a failed operation earns an entry
    too, carrying its failure on the operation it names. A run that is not a
    manual tool run in this conversation, or one the live claim itself owns,
    resolves to nothing.
    """
    session, run, _ = _claim_rows(db, claim=claim, require_owner=True)
    if session.id != session_id:
        raise SessionAdmissionError("manual outcome belongs to another session")
    outcome_run = db.get(Run, outcome_id)
    if (
        outcome_run is None
        or outcome_run.kind != "tool"
        or outcome_run.conversation_id != session.conversation_id
        or outcome_run.id == run.id
    ):
        raise SessionAdmissionError("manual outcome is not committed under this run")
    operations = (
        db.query(ToolOperation)
        .filter(
            ToolOperation.run_id == outcome_id,
            ToolOperation.conversation_id == session.conversation_id,
            ToolOperation.status.in_(("succeeded", "failed")),
        )
        .order_by(ToolOperation.created_at, ToolOperation.id)
        .all()
    )
    if not operations:
        raise SessionAdmissionError("manual outcome is not committed under this run")
    entries: list[SessionEntry] = []
    for position, operation in enumerate(operations):
        stable_id = (
            f"manual-outcome:{outcome_id}"
            if position == 0
            else f"manual-outcome:{outcome_id}:{operation.id}"
        )
        existing = (
            db.query(SessionEntry)
            .filter(
                SessionEntry.session_id == session.id,
                SessionEntry.stable_id == stable_id,
            )
            .one_or_none()
        )
        if existing is not None:
            entries.append(existing)
            continue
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
            reference_type="operation",
            reference_id=str(operation.id),
        )
        db.add(entry)
        db.flush()
        entries.append(entry)
    return entries[0]
